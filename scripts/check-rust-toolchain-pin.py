#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml==6.0.4"]
# ///
r"""check-rust-toolchain-pin.py: every CI job that uses Rust installs the pinned
toolchain and then asserts, at run time, that the pinned toolchain is what
runs; this check holds what that run-time step cannot see for itself.

    uv run scripts/check-rust-toolchain-pin.py             check .github/workflows and .github/actions
    uv run scripts/check-rust-toolchain-pin.py --selftest  plant each fault below in a copy and
                                                           require its own message

THE TWO HALVES. scripts/assert-rust-toolchain.sh is the primary control. It runs
as the step right after each dtolnay/rust-toolchain step and asks cargo, rustc,
rustdoc and rustup what they are: release, commit, host and, on an msrv leg,
the toolchain's path; it fails on an override variable, a cargo config that may
set the compiler or [env], and a toolchain file. So whatever moves the toolchain
before that step (a job's or step's env, the shell or its defaults, PATH,
BASH_ENV, a container image, Rust from apt or a tarball, run text built by an
expression, a YAML tag) is caught there, by what runs, and this check has no
rule for any of it.

What a run-time step cannot see is whether it runs at all, where, and on which
legs; which actions run, as an action may do anything, before it or after; and
files in the tree that cargo reads below the folder the step runs in. Those are
this check's:

  - Every Rust job (one with a dtolnay/rust-toolchain step, an assertion step,
    or a run that names cargo, rustc or rustdoc) has exactly one
    dtolnay/rust-toolchain step, and the step right after it is the assertion,
    under the same `if:` as the install; no step before the install has a run
    that names cargo, rustc or rustdoc. An assertion step anywhere else is
    refused. The install's `if:` is absent or one of INSTALL_IFS, the forms in
    use, and the install carries only name, if, uses and with.
  - The install's `with` holds toolchain and, optionally, components, which
    fullmatches COMPONENTS (the action splices it into a command line). The
    toolchain is the stable pin, STABLE_VERSION as the assertion script itself
    sets it, as a quoted literal, or one of EXPRESSIONS with that pin inside,
    character for character. A literal install is asserted with `stable`; an
    expression install, whose version comes from the matrix leg, is asserted
    with the leg (ASSERT_LEG).
  - For an expression, the job's matrix is an include list and nothing else,
    and its `if:` is one of the forms in use that keep it to Rust legs. A leg
    whose binding is rust, compared case-folded as GitHub compares strings, has
    the toolchain `stable`, rust-version itself, or (only under the expression
    that maps it) `msrv`. No leg holds an expression, and no leg has two keys
    that differ only in case.
  - Every `uses:` is one of ALLOWED_USES, the 15 actions in use at their pinned
    commits, or a local path; and every one of them is in use. A step's local action normalizes, as written,
    under .github/actions/, is a folder with an action.yml, is composite, and
    holds no Rust step; a job's reusable workflow is a file in
    .github/workflows itself, written as its plain path. Nothing under
    .github/workflows or .github/actions is a symlink.
  - A run that mentions cargo-audit, or runs `cargo audit`, is exactly the
    pinned install line, the assertion line AUDIT_ASSERT with the install's
    version, and AUDIT_RUN, each followed by a newline, in a step whose
    keys are only name, id, continue-on-error and run; no action is handed
    cargo-audit; there is at least one install and one version in all.
    The installed cargo-audit is then checked at run time by the assertion
    script's --cargo-audit mode, which the exact form above requires between
    the install and the audit, with the install's own version.
  - No rust-toolchain or rust-toolchain.toml, by any case, at any depth of the
    repository, and no .cargo/config or .cargo/config.toml (nor a .cargo that
    is a file or a link). The assertion reads the folders from where it runs
    up, and those below it, but cargo also runs in folders it may not reach.
  - The workflows (.github/workflows/*.yml and *.yaml, extension in any case)
    and the composite actions are parsed as YAML with the parser pinned above;
    a key twice in one mapping, or a merge key (<<), is refused, as the parser
    and GitHub would read either differently.

OUT OF SCOPE, here and at run time: a deliberate toolchain switch after the
assertion step (a later run that calls rustup, writes GITHUB_ENV or
GITHUB_PATH, writes a toolchain file, or calls another cargo by its path);
caches (a restored ~/.cargo/bin, say); what the runner image holds; and a
script's own choice of toolchain inside it. For example scripts/api-surface.py
installs a dated nightly for its own use; that pin is exact, but this check
does not read it. cargo-audit's run text is read as text: a run that spells
its name another way (quotes, a variable) is not seen.

The exit code is the verdict: 0 only when the check passed (or, for
--selftest, when every planted fault was refused with its own message and the
unplanted copy and the controls passed).
"""

import argparse
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ASSERT_SCRIPT = "scripts/assert-rust-toolchain.sh"
TOOLCHAIN_ACTION = "dtolnay/rust-toolchain@6bed0761d98439e5a578e2877258200ad565ba87"
# Every action in use, at the commit in use (one per pair; actions/cache's two
# halves are separate actions). Raising one is an edit here in the same change.
ALLOWED_USES = frozenset({
    "actions/cache/restore@55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
    "actions/cache/save@55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
    "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc",
    "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
    "actions/setup-go@d8cbb8045d7f43706b9177cceb36c1f91a6644d5",
    "actions/setup-node@8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce",
    "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
    "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
    TOOLCHAIN_ACTION,
    "golangci/golangci-lint-action@ba0d7d2ec06a0ea1cb5fa41b2e4a3ab91d21278a",
    "pnpm/action-setup@73e46992e05b19abd31f2f3c20e0e7370d762115",
    "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086",
    "rust-lang/crates-io-auth-action@3268eb413133e2960fa4ae0e963ca76380c54cd9",
    "sigstore/cosign-installer@881c63bd87e38389154debd8331404ce7ca8a3ab",
})
# GitHub's step keys; any other key (`Uses`, say) is not read the same way by GitHub and by this check.
STEP_KEYS = {"id", "if", "name", "uses", "run", "shell", "with", "env", "continue-on-error",
             "timeout-minutes", "working-directory"}
INSTALL_KEYS = {"name", "if", "uses", "with"}
WITH_KEYS = {"toolchain", "components"}
COMPONENTS = re.compile(r"[a-z-]+(, [a-z-]+)*")
# The install `if:` forms in use. An expression install needs one that keeps it to Rust legs.
RUST_LEG_IFS = {
    "matrix.binding == 'rust'",
    "steps.gate.outputs.run == 'true' && matrix.binding == 'rust'",
    "steps.runner_file.outputs.exists == 'true' && matrix.binding == 'rust'",
}
INSTALL_IFS = RUST_LEG_IFS | {None, "steps.runners.outputs.rust == 'true'"}
# The toolchain expressions in use, with {stable} for the stable pin. `stable`
# maps that label to the pin; `msrv` also maps `msrv` to the job's msrv step.
EXPRESSIONS = {
    "stable": "${{ matrix.toolchain == 'stable' && '{stable}' || matrix.toolchain }}",
    "msrv": "${{ matrix.toolchain == 'msrv' && steps.msrv.outputs.version || "
    "matrix.toolchain == 'stable' && '{stable}' || matrix.toolchain }}",
}
EXPRESSION_PATTERNS = {
    kind: re.compile(re.escape(text).replace(re.escape("{stable}"), "([0-9]+\\.[0-9]+\\.[0-9]+)"))
    for kind, text in EXPRESSIONS.items()
}
ASSERT_STABLE = {"run": f"{ASSERT_SCRIPT} stable"}
ASSERT_LEG = {"env": {"RUST_LEG": "${{ matrix.toolchain }}"}, "run": f'{ASSERT_SCRIPT} "$RUST_LEG"'}
ASSERT_SELFTEST = f"{ASSERT_SCRIPT} --selftest"
USES_RUST = re.compile(r"\b(cargo|rustc|rustdoc)\b")
FULL = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
AUDIT_INSTALL = re.compile(r'cargo install cargo-audit --locked --version "=([0-9]+\.[0-9]+\.[0-9]+)"')
AUDIT_ASSERT = f'{ASSERT_SCRIPT} --cargo-audit "{{}}"'
AUDIT_RUN = 'cd rust && "$HOME/.cargo/bin/cargo-audit" audit'
AUDIT_MENTION = re.compile(r"cargo-audit|(^|&&|\|\||[;|({`]|\$\()\s*cargo\s+audit\b", re.MULTILINE)
AUDIT_STEP_KEYS = {"name", "id", "continue-on-error", "run"}
TOOLCHAIN_FILES = ("rust-toolchain", "rust-toolchain.toml")
CARGO_CONFIGS = ("config", "config.toml")


class Loader(yaml.SafeLoader):
    """PyYAML's safe loader, refusing a key that appears twice in one mapping
    (PyYAML keeps the last one silently) and a merge key (PyYAML merges it,
    GitHub does not)."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = []
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    raise yaml.constructor.ConstructorError(
                        None, None, "a merge key (<<), which GitHub does not merge", key_node.start_mark)
                key = self.construct_object(key_node, deep=True)
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"the key {key!r} appears twice in one mapping", key_node.start_mark)
                seen.append(key)
        return super().construct_mapping(node, deep=deep)


def stable_pin(root):
    """STABLE_VERSION as the assertion script sets it, or None."""
    try:
        text = (Path(root) / ASSERT_SCRIPT).read_text(encoding="utf-8")
    except OSError:
        return None
    found = re.findall(r"(?m)^STABLE_VERSION=([0-9]+\.[0-9]+\.[0-9]+)$", text)
    return found[0] if len(found) == 1 else None


def msrv(root):
    """rust-version from root's rust/Cargo.toml, MAJOR.MINOR, or None."""
    try:
        text = (Path(root) / "rust" / "Cargo.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'(?m)^rust-version\s*=\s*"([0-9]+\.[0-9]+)"', text)
    return m.group(1) if m else None


def repository_files(root):
    """The repository's files, relative: the git work tree's (tracked, and
    untracked but not ignored) when root is one, else every file under root."""
    root = Path(root)
    if (root / ".git").exists():
        r = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
        )
        if r.returncode != 0:
            raise OSError(f"git ls-files failed: {r.stderr.decode(errors='replace').strip()}")
        return sorted(n for n in r.stdout.decode("utf-8", errors="replace").split("\0") if n)
    out = []
    for d, dirs, files in os.walk(root):
        for f in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
            out.append(os.path.relpath(os.path.join(d, f), root))
    return sorted(out)


def file_problems(names):
    """A toolchain file at any depth, by any case; a cargo config; a .cargo that is not a folder."""
    out = []
    for name in names:
        parts = [p.casefold() for p in Path(name).parts]
        if parts[-1] in TOOLCHAIN_FILES:
            out.append(f"{name}: a toolchain file outranks the install below its folder, where the assertion may not run")
        elif parts[-1] == ".cargo":
            out.append(f"{name}: a .cargo that is a file or a link, so the cargo config behind it cannot be read here")
        elif len(parts) > 1 and parts[-2] == ".cargo" and parts[-1] in CARGO_CONFIGS:
            out.append(f"{name}: a cargo config can set the compiler or [env] for cargo below its folder")
    return out


def strings_in(value):
    """Every string inside a YAML value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings_in(k)
            yield from strings_in(v)
    elif isinstance(value, (list, tuple, set)):
        for v in value:
            yield from strings_in(v)


def describe(step):
    if not isinstance(step, dict):
        return f"is {step!r}"[:100]
    if isinstance(step.get("run"), str):
        return f"runs {step['run'].strip().splitlines()[0][:80]!r}" if step["run"].strip() else "runs nothing"
    if "uses" in step:
        return f"uses {step['uses']!r}"
    return f"is {step.get('name')!r}"


def is_assertion(step):
    return (isinstance(step, dict) and isinstance(step.get("run"), str)
            and "assert-rust-toolchain.sh" in step["run"] and step["run"] != ASSERT_SELFTEST
            and not AUDIT_INSTALL.match(step["run"]))  # the cargo-audit step, read by Checker.audit


class Checker:
    def __init__(self, github, stable, minimum):
        self.github = github
        self.stable = stable
        self.minimum = minimum
        self.errors = []
        self.rust_jobs = 0
        self.audits = {}
        self.used = set()

    def fail(self, message):
        self.errors.append(message)

    def document(self, rel, path):
        try:
            doc = yaml.load(path.read_text(encoding="utf-8"), Loader=Loader)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
            self.fail(f"{rel}: is not YAML this check reads: {' '.join(str(e).split())}")
            return None
        if not isinstance(doc, dict):
            self.fail(f"{rel}: the document is not a mapping")
            return None
        return doc

    # ---------------------------------------------------------------- workflows

    def workflow(self, rel, doc):
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            self.fail(f"{rel}: jobs is not a mapping")
            return
        for jid, job in jobs.items():
            where = f"{rel} jobs.{jid}"
            if not isinstance(job, dict):
                self.fail(f"{where}: the job is not a mapping")
                continue
            if "uses" in job:
                self.job_uses(where, job["uses"])
            steps = job.get("steps", [])
            if not isinstance(steps, list):
                self.fail(f"{where}: steps is not a list")
                continue
            for i, step in enumerate(steps):
                self.step(f"{where}.steps[{i}]", step)
            self.rust_job(where, job, steps)

    def job_uses(self, where, uses):
        if not isinstance(uses, str):
            self.fail(f"{where}: uses is not a string: {uses!r}")
            return
        norm = posixpath.normpath(uses[2:]) if uses.startswith("./") else None
        if not (norm and norm == uses[2:] and posixpath.dirname(norm) == ".github/workflows" and "@" not in uses
                and (self.github / norm[len(".github/"):]).is_file()):
            self.fail(f"{where}: calls the workflow {uses!r}, not one under ./.github/workflows/ that this check reads")

    def step(self, where, step):
        if not isinstance(step, dict):
            self.fail(f"{where}: a step that is not a mapping")
            return
        unknown = sorted(str(k) for k in step if k not in STEP_KEYS)
        if unknown:
            self.fail(f"{where}: step key(s) {unknown} are not GitHub's, so GitHub and this check read the step differently")
        if "uses" in step:
            self.uses(where, step["uses"])
            if any("cargo-audit" in s for s in strings_in(step.get("with"))):
                self.fail(f"{where}: hands cargo-audit to an action, whose version this check cannot see")
        if "run" in step:
            if not isinstance(step["run"], str):
                self.fail(f"{where}: run is not a string")
            else:
                self.audit(where, step)

    def uses(self, where, uses):
        if not isinstance(uses, str):
            self.fail(f"{where}: uses is not a string: {uses!r}")
        elif uses.startswith("./"):
            self.local_action(where, uses)
        elif uses not in ALLOWED_USES:
            self.fail(f"{where}: uses {uses!r}, which is not one of the {len(ALLOWED_USES)} actions in use at their pinned commits")
        else:
            self.used.add(uses)

    def local_action(self, where, uses):
        rel = uses[2:]
        norm = posixpath.normpath(rel)
        if not (norm == rel.rstrip("/") and norm.startswith(".github/actions/") and "@" not in uses):
            self.fail(f"{where}: local uses {uses!r} is not a plain path under ./.github/actions/, where this check reads actions")
            return
        folder = self.github.parent / norm
        if not any((folder / name).is_file() for name in ("action.yml", "action.yaml")):
            self.fail(f"{where}: local uses {uses!r} has no action.yml this check reads")

    def audit(self, where, step):
        run = step["run"]
        if not AUDIT_MENTION.search(run):
            return
        lines = run.split("\n")
        m = AUDIT_INSTALL.fullmatch(lines[0])
        if m:
            want = AUDIT_ASSERT.format(m.group(1))
            if run == f"{lines[0]}\n{AUDIT_RUN}\n":
                self.fail(f"{where}: the cargo-audit step has no `{want}` line between the install and the audit run")
                return
            if run == f"{lines[0]}\n{AUDIT_RUN}\n{want}\n":
                self.fail(f"{where}: the cargo-audit assertion `{want}` comes after the audit run, not before it")
                return
            asked = re.fullmatch(re.escape(AUDIT_ASSERT).replace(re.escape("{}"), "([0-9]+\\.[0-9]+\\.[0-9]+)"),
                                 lines[1] if len(lines) > 1 else "")
            if asked and asked.group(1) != m.group(1) and run == f"{lines[0]}\n{lines[1]}\n{AUDIT_RUN}\n":
                self.fail(f"{where}: the cargo-audit assertion asks for {asked.group(1)}, but the install pins {m.group(1)}")
                return
        if not (m and run == f"{lines[0]}\n{AUDIT_ASSERT.format(m.group(1))}\n{AUDIT_RUN}\n"):
            self.fail(
                f"{where}: a run that mentions cargo-audit or runs cargo audit is not exactly "
                f'`cargo install cargo-audit --locked --version "=X.Y.Z"`, then '
                f"`{AUDIT_ASSERT.format('X.Y.Z')}` with the same version, then `{AUDIT_RUN}`: {run[:240]!r}"
            )
            return
        extra = sorted(str(k) for k in step if k not in AUDIT_STEP_KEYS)
        if extra:
            self.fail(f"{where}: the cargo-audit step carries {extra}; only name, id, continue-on-error and run")
            return
        self.audits.setdefault(m.group(1), []).append(where)

    def rust_job(self, where, job, steps):
        installs = [i for i, s in enumerate(steps) if isinstance(s, dict) and s.get("uses") == TOOLCHAIN_ACTION]
        asserts = [i for i, s in enumerate(steps) if is_assertion(s)]
        uses_rust = [i for i, s in enumerate(steps)
                     if isinstance(s, dict) and isinstance(s.get("run"), str) and USES_RUST.search(s["run"])]
        if not (installs or asserts or uses_rust):
            return
        self.rust_jobs += 1
        if len(installs) != 1:
            if installs:
                self.fail(f"{where}: {len(installs)} dtolnay/rust-toolchain steps; a Rust job has one, then the assertion")
            else:
                self.fail(f"{where}: names cargo, rustc or rustdoc, or asserts a toolchain, but has no "
                          "dtolnay/rust-toolchain step, so the runner image's Rust would run")
            return
        i = installs[0]
        at = f"{where}.steps[{i}]"
        kind = self.install(at, steps[i], job)
        early = [j for j in uses_rust if j < i]
        if early:
            self.fail(f"{where}.steps[{early[0]}]: names cargo, rustc or rustdoc before the dtolnay/rust-toolchain "
                      f"step, so it runs ahead of the install and the assertion")
        if i + 1 >= len(steps) or not is_assertion(steps[i + 1]):
            after = describe(steps[i + 1]) if i + 1 < len(steps) else "is missing"
            self.fail(f"{at}: the step after the dtolnay/rust-toolchain step must be the assertion "
                      f"({ASSERT_SCRIPT}), and it {after}")
        else:
            self.assertion(f"{where}.steps[{i + 1}]", steps[i + 1], steps[i], kind)
        for j in asserts:
            if j != i + 1:
                self.fail(f"{where}.steps[{j}]: an assertion step that is not the step right after the "
                          "dtolnay/rust-toolchain step")

    def install(self, where, step, job):
        """The kind of the install's toolchain: 'literal', 'stable' or 'msrv' (the expressions), or None."""
        extra = sorted(str(k) for k in step if k not in INSTALL_KEYS)
        if extra:
            self.fail(f"{where}: the dtolnay/rust-toolchain step carries {extra}, which can skip, move or redirect the install")
        cond = step.get("if")
        if cond not in INSTALL_IFS:
            self.fail(f"{where}: the dtolnay/rust-toolchain step's if {cond!r} is not one of the forms in use")
        inputs = step.get("with")
        if not isinstance(inputs, dict) or "toolchain" not in inputs:
            self.fail(f"{where}: dtolnay/rust-toolchain step has no toolchain input")
            return None
        extra = sorted(str(k) for k in inputs if k not in WITH_KEYS)
        if extra:
            self.fail(f"{where}: with holds {extra}, which this check does not read")
        if "components" in inputs:
            comp = inputs["components"]
            if not (isinstance(comp, str) and COMPONENTS.fullmatch(comp)):
                self.fail(f"{where}: components {comp!r} is not a list of names like 'clippy, rustfmt' "
                          "(the action splices it into its install command line)")
        value = inputs["toolchain"]
        if not isinstance(value, str):
            self.fail(f"{where}: toolchain {value!r} is not a string (quote a version)")
            return None
        if value == self.stable:
            return "literal"
        if "${{" in value:
            for kind, pattern in EXPRESSION_PATTERNS.items():
                m = pattern.fullmatch(value)
                if m:
                    if m.group(1) != self.stable:
                        self.fail(f"{where}: the toolchain expression installs {m.group(1)}, not the pin {self.stable} "
                                  f"that {ASSERT_SCRIPT} asserts")
                    if cond not in RUST_LEG_IFS:
                        self.fail(f"{where}: an expression toolchain step's if {cond!r} is not one that keeps it to Rust legs")
                    self.matrix(where, kind, job)
                    return kind
            self.fail(f"{where}: toolchain expression {value!r} is not one this check accepts")
            return None
        if FULL.fullmatch(value):
            self.fail(f"{where}: toolchain {value!r} is not the pin {self.stable} that {ASSERT_SCRIPT} asserts")
        else:
            self.fail(f"{where}: toolchain {value!r} is not the exact pin {self.stable}")
        return None

    def assertion(self, where, step, install, kind):
        want = dict(ASSERT_LEG if kind in ("stable", "msrv") else ASSERT_STABLE)
        got = {k: v for k, v in step.items() if k not in ("name", "if")}
        if got != want:
            shown = " with env " + repr(want["env"]) if "env" in want else ""
            self.fail(f"{where}: the assertion step is not exactly `run: {want['run']}`{shown} "
                      f"(and optionally a name), as this install needs: {got!r}"[:400])
        if step.get("if") != install.get("if"):
            self.fail(f"{where}: the assertion's if {step.get('if')!r} is not the install's {install.get('if')!r}, "
                      "so one can run without the other")

    def matrix(self, where, kind, job):
        strategy = job.get("strategy")
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        if not isinstance(matrix, dict) or set(matrix) != {"include"}:
            shown = sorted(matrix) if isinstance(matrix, dict) else matrix
            self.fail(f"{where}: the job's matrix is {shown!r}; only an include list is read")
            return
        include = matrix["include"]
        if not isinstance(include, list):
            self.fail(f"{where}: the job's matrix include is not a list")
            return
        legs = 0
        for i, entry in enumerate(include):
            at = f"{where} include[{i}]"
            if not isinstance(entry, dict):
                self.fail(f"{at}: is not a mapping")
                continue
            if any("${{" in s for s in strings_in(entry)):
                self.fail(f"{at}: a leg holds an expression, which GitHub evaluates before the install")
                continue
            folded = [k.casefold() for k in entry if isinstance(k, str)]
            if len(set(folded)) != len(entry):
                self.fail(f"{at}: two of the leg's keys differ only in case: {sorted(map(str, entry))}")
                continue
            binding = entry.get("binding")
            if not isinstance(binding, str):
                self.fail(f"{at}: has no binding string, so its leg cannot be attributed")
                continue
            if binding.casefold() != "rust":
                continue
            legs += 1
            label = entry.get("toolchain")
            if label == "stable" or (label is not None and label == self.minimum):
                continue
            if label == "msrv":
                if kind != "msrv":
                    self.fail(f"{at}: matrix leg 'msrv' is not mapped by this expression")
                continue
            self.fail(f"{at}: matrix leg toolchain {label!r} is not stable, msrv or rust-version {self.minimum}")
        if legs == 0:
            self.fail(f"{where}: no Rust leg in the job's matrix, so its labels cannot be checked")

    # ------------------------------------------------------------------ actions

    def action(self, rel, doc):
        runs = doc.get("runs")
        if not isinstance(runs, dict):
            self.fail(f"{rel}: runs is not a mapping")
            return
        if runs.get("using") != "composite":
            self.fail(f"{rel}: is not a composite action (using {runs.get('using')!r}), so it runs code this check does not read")
            return
        steps = runs.get("steps", [])
        if not isinstance(steps, list):
            self.fail(f"{rel} runs: steps is not a list")
            return
        for i, step in enumerate(steps):
            where = f"{rel} runs.steps[{i}]"
            self.step(where, step)
            if isinstance(step, dict) and (step.get("uses") == TOOLCHAIN_ACTION or is_assertion(step) or (
                    isinstance(step.get("run"), str) and USES_RUST.search(step["run"]))):
                self.fail(f"{where}: a local action holds a Rust step; Rust steps go in a workflow job, "
                          "where the install and the assertion are checked")


def symlinks(github):
    """Every symlink at or under .github/workflows and .github/actions, and those folders and .github itself."""
    out = [p for p in (github, github / "workflows", github / "actions") if p.is_symlink()]
    for top in (github / "workflows", github / "actions"):
        if top.is_dir() and not top.is_symlink():
            for d, dirs, files in os.walk(top):
                out += [Path(d, x) for x in dirs + files if Path(d, x).is_symlink()]
    return out


def check(workflows, root=ROOT):
    """Failure messages for the workflows folder (and the actions folder beside
    it), with the assertion script, rust/Cargo.toml and the repository's files
    read from root; and the stable pin."""
    workflows = Path(workflows)
    github = workflows.parent
    stable, minimum = stable_pin(root), msrv(root)
    c = Checker(github, stable, minimum)
    if stable is None:
        c.fail(f"{ASSERT_SCRIPT}: no single STABLE_VERSION=X.Y.Z line, so the pin the assertion holds is unknown")
    if minimum is None:
        c.fail("rust/Cargo.toml: no rust-version line")
    for link in symlinks(github):
        c.fail(f"{link.relative_to(github.parent).as_posix()}: a symlink, which GitHub and this check may read differently")
    if not workflows.is_dir():
        c.fail(f"{workflows}: is not a folder")
    files = sorted(p for p in workflows.iterdir() if p.suffix.casefold() in (".yml", ".yaml") and p.is_file()) \
        if workflows.is_dir() else []
    for path in files:
        rel = path.relative_to(github).as_posix()
        doc = c.document(rel, path)
        if doc is not None:
            c.workflow(rel, doc)
    actions = github / "actions"
    if actions.is_dir() and not actions.is_symlink():
        for path in sorted(p for p in actions.rglob("*") if p.name.casefold() in ("action.yml", "action.yaml")):
            rel = path.relative_to(github).as_posix()
            doc = c.document(rel, path)
            if doc is not None:
                c.action(rel, doc)
    try:
        for problem in file_problems(repository_files(root)):
            c.fail(problem)
    except OSError as e:
        c.fail(f"{root}: the repository's files cannot be listed for toolchain files and cargo configs: {e}")
    if c.rust_jobs == 0:
        c.fail(f"{workflows}: no Rust job found, so the check would verify nothing")
    for unused in sorted(ALLOWED_USES - c.used):
        c.fail(f"ALLOWED_USES: {unused} is in no workflow or action; the list holds exactly the actions in use")
    if not c.audits:
        c.fail(f"{workflows}: no cargo-audit install found, so its pin is not checked")
    if len(c.audits) > 1:
        c.fail(f"{workflows}: cargo-audit installs at {sorted(c.audits)}; one version in all")
    return c.errors, c


# ------------------------------------------------------------------ selftest

PLANTED = """on: push
jobs:
  planted:
    runs-on: ubuntu-latest
    steps:
{steps}"""

DT = TOOLCHAIN_ACTION
MATRIX_JOB = """on: push
jobs:
  planted:
    runs-on: x
    strategy:
      matrix:
{matrix}
    steps:
      - if: matrix.binding == 'rust'
        uses: {dt}
        with:
          toolchain: {tc}
      - if: matrix.binding == 'rust'
        env:
          RUST_LEG: ${{{{ matrix.toolchain }}}}
        run: scripts/assert-rust-toolchain.sh "$RUST_LEG"
"""


def selftest():
    work = Path(tempfile.mkdtemp(prefix="rust-pin-selftest-"))
    try:
        base = work / "base"
        shutil.copytree(ROOT / ".github" / "workflows", base / ".github" / "workflows", symlinks=True)
        if (ROOT / ".github" / "actions").is_dir():
            shutil.copytree(ROOT / ".github" / "actions", base / ".github" / "actions", symlinks=True)
        (base / "rust").mkdir()
        shutil.copy(ROOT / "rust" / "Cargo.toml", base / "rust" / "Cargo.toml")
        (base / "scripts").mkdir()
        shutil.copy(ROOT / ASSERT_SCRIPT, base / ASSERT_SCRIPT)
        errors, c = check(base / ".github" / "workflows", base)
        if errors or not c.stable:
            print("selftest FAIL: the unplanted copy does not pass:\n  " + "\n  ".join(errors))
            return 1
        pin, minimum = c.stable, c.minimum
        installs = AUDIT_INSTALL.findall((base / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
        if len(installs) != 1:
            print(f"selftest FAIL: ci.yml should hold one cargo-audit install to plant on, not {installs}")
            return 1
        audit_line = f'cargo install cargo-audit --locked --version "={installs[0]}"'
        audit_assert = AUDIT_ASSERT.format(installs[0])

        def edit(fname, old, new, count=1, regex=False):
            def plant(d):
                p = d / ".github" / "workflows" / fname
                text = p.read_text(encoding="utf-8")
                out = re.sub(old, new, text, count=count) if regex else text.replace(old, new, count)
                if out == text:
                    raise SystemExit(f"selftest FAIL: a plant changed nothing in {fname}: {old[:60]!r}")
                p.write_text(out, encoding="utf-8")
            return plant

        def write(rel, text):
            def plant(d):
                p = d / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text, encoding="utf-8")
            return plant

        def steps(*lines):
            return write(".github/workflows/planted.yml", PLANTED.format(steps="".join(f"      {s}\n" for s in lines)))

        def both(*plants):
            def plant(d):
                for p in plants:
                    p(d)
            return plant

        def only(text):
            def plant(d):
                for p in (d / ".github" / "workflows").iterdir():
                    p.unlink()
                write(".github/workflows/only.yml", text)(d)
            return plant

        def link(rel, target, is_dir):
            def plant(d):
                p = d / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.symlink_to(target, target_is_directory=is_dir)
            return plant

        literal = f'toolchain: "{pin}"'
        stable_expr = EXPRESSIONS["stable"].replace("{stable}", pin)
        assert_stable = f"- name: assert\n        run: {ASSERT_STABLE['run']}\n"
        # The ci.yml rust job's install, its assertion, and the step after.
        rust_install = "          components: clippy, rustfmt\n      - name: the Rust toolchain that runs is the pinned one"
        between = lambda line: edit("ci.yml", rust_install, f"          components: clippy, rustfmt\n      - run: {line}\n"
                                    "      - name: the Rust toolchain that runs is the pinned one")
        rel_install = "      - uses: " + DT + " # stable branch\n        with:\n          " + literal + "\n      - name: the Rust toolchain"
        abi_leg = "          - {binding: rust, toolchain: stable, os: darwin-arm64, runner: macos-latest}\n"
        abi_if = r"if: matrix.binding == 'rust'(\n\s*uses: dtolnay)"
        go_leg = "          - {binding: go, toolchain: nightly, os: linux-amd64, runner: ubuntu-latest}\n"
        composite = "name: setup\nruns:\n  using: composite\n  steps:\n    - {step}\n"
        rust_leg = "        include:\n          - {binding: rust, toolchain: stable}"

        plants = [
            # -- YAML and shape
            ("a key twice", edit("v1-goldens.yml", literal, f"{literal}\n          toolchain: nightly"), "appears twice", "v1-goldens.yml"),
            ("a merge key", edit("v1-goldens.yml", f"        with:\n          {literal}", f"        with:\n          <<: {{toolchain: nightly}}\n          {literal}"),
             "a merge key (<<)", "v1-goldens.yml"),
            ("a file that is not YAML", write(".github/workflows/planted.yml", "on: push\njobs: [\n"), "is not YAML this check reads", "planted.yml"),
            ("two documents in one file", write(".github/workflows/planted.yml", "on: push\njobs: {}\n---\non: push\njobs: {}\n"),
             "expected a single document", "planted.yml"),
            ("a workflow that is not a mapping", write(".github/workflows/planted.yml", "- a\n"), "the document is not a mapping", "planted.yml"),
            ("jobs that are not a mapping", write(".github/workflows/planted.yml", "on: push\njobs: [a]\n"), "jobs is not a mapping", "planted.yml"),
            ("a job that is not a mapping", write(".github/workflows/planted.yml", "on: push\njobs:\n  a: b\n"), "the job is not a mapping", "planted.yml"),
            ("steps that are not a list", write(".github/workflows/planted.yml", "on: push\njobs:\n  a:\n    steps: b\n"), "steps is not a list", "planted.yml"),
            ("a step that is not a mapping", steps("- b"), "a step that is not a mapping", "planted.yml"),
            ("a step key in another case",
             edit("v1-goldens.yml", f"        uses: {DT} # stable branch\n        with:\n          {literal}",
                  f"        Uses: {DT} # stable branch\n        with:\n          toolchain: nightly"),
             "step key(s) ['Uses'] are not GitHub's", "v1-goldens.yml"),
            ("the workflows folder gone", lambda d: shutil.rmtree(d / ".github" / "workflows"), "is not a folder", "workflows"),
            ("a floating install in a .YML workflow",
             write(".github/workflows/Planted.YML", PLANTED.format(steps=f"      - uses: {DT}\n        with:\n          toolchain: nightly\n"
                                                                         f"      {assert_stable}")),
             "toolchain 'nightly' is not the exact pin", "Planted.YML"),
            ("a symlinked workflow", link(".github/workflows/linked.yml", "../../elsewhere.yml", False), "a symlink", "workflows/linked.yml"),
            ("a symlinked action folder",
             both(write("tools/setup-rust/action.yml", composite.format(step="run: echo hi")),
                  link(".github/actions/setup-rust", "../../tools/setup-rust", True)),
             "a symlink", ".github/actions/setup-rust"),
            # -- actions
            ("another toolchain action", steps("- uses: actions-rs/toolchain@v1"), "uses 'actions-rs/toolchain@v1', which is not one of", "planted.yml"),
            ("dtolnay/rust-toolchain at another commit", edit("v1-real.yml", DT, "dtolnay/rust-toolchain@" + "f" * 40),
             "uses 'dtolnay/rust-toolchain@ffff", "v1-real.yml"),
            ("dtolnay/rust-toolchain at a branch", edit("release-rust.yml", DT, "dtolnay/rust-toolchain@stable"),
             "uses 'dtolnay/rust-toolchain@stable', which is not one of", "release-rust.yml"),
            ("the action's owner in another case", edit("v1-goldens.yml", "uses: dtolnay/", "uses: DTolnay/"),
             "uses 'DTolnay/rust-toolchain@", "v1-goldens.yml"),
            ("a docker step", steps("- uses: docker://rust:latest"), "uses 'docker://rust:latest', which is not one of", "planted.yml"),
            ("fail-open: an action named for cargo, not rust", steps("- uses: someone/setup-cargo@" + "0" * 40),
             "uses 'someone/setup-cargo@", "planted.yml"),
            ("fail-open: an action named Rust in capitals", steps("- uses: actions-Rust-lang/setup-Rust-Toolchain@" + "0" * 40),
             "uses 'actions-Rust-lang/setup-Rust-Toolchain@", "planted.yml"),
            ("uses that is not a string", steps("- uses: [a]"), "uses is not a string", "planted.yml"),
            ("an allowed action no longer in use", edit("ci.yml", "golangci/golangci-lint-action@ba0d7d2ec06a0ea1cb5fa41b2e4a3ab91d21278a",
                                                        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"),
             "ALLOWED_USES: golangci/golangci-lint-action@ba0d7d2ec06a0ea1cb5fa41b2e4a3ab91d21278a is in no workflow", "ALLOWED_USES"),
            ("a local action outside .github", steps("- uses: ./tools/setup-rust"),
             "local uses './tools/setup-rust' is not a plain path under ./.github/actions/", "planted.yml"),
            ("a local action reached through ..", steps("- uses: ./.github/actions/../../tools/setup-rust"),
             "local uses './.github/actions/../../tools/setup-rust' is not a plain path", "planted.yml"),
            ("the repository root as an action", steps("- uses: ./"), "local uses './' is not a plain path", "planted.yml"),
            ("a local action that is not there", steps("- uses: ./.github/actions/missing"),
             "local uses './.github/actions/missing' has no action.yml", "planted.yml"),
            ("a node action", write(".github/actions/setup/action.yml", "name: s\nruns:\n  using: node24\n  main: index.js\n"),
             "is not a composite action (using 'node24')", "actions/setup/action.yml"),
            ("a docker action", write(".github/actions/build/action.yaml", "name: b\nruns:\n  using: docker\n  image: Dockerfile\n"),
             "is not a composite action (using 'docker')", "actions/build/action.yaml"),
            ("a composite action with a Rust step",
             write(".github/actions/setup/action.yml", composite.format(step=f"uses: {DT}\n      with:\n        {literal}")),
             "a local action holds a Rust step", "actions/setup/action.yml"),
            ("a composite action that runs cargo",
             write(".github/actions/build/action.yml", composite.format(step="run: cd rust && cargo build\n      shell: bash")),
             "a local action holds a Rust step", "actions/build/action.yml"),
            ("an action whose runs is not a mapping", write(".github/actions/x/action.yaml", "name: x\nruns: composite\n"),
             "runs is not a mapping", "actions/x/action.yaml"),
            ("a reusable workflow from elsewhere",
             write(".github/workflows/planted.yml", "on: push\njobs:\n  planted:\n    uses: someone/shared/.github/workflows/x.yml@" + "0" * 40 + "\n"),
             "calls the workflow 'someone/shared/", "planted.yml"),
            ("a local reusable workflow reached through ..",
             write(".github/workflows/planted.yml", "on: push\njobs:\n  planted:\n    uses: ./.github/workflows/../../x.yml\n"),
             "calls the workflow './.github/workflows/../../x.yml'", "planted.yml"),
            # -- the install
            ("a literal floating channel", edit("v1-goldens.yml", literal, "toolchain: nightly"), "toolchain 'nightly' is not the exact pin", "v1-goldens.yml"),
            ("another exact version", edit("release-rust.yml", literal, 'toolchain: "1.99.9"'),
             "toolchain '1.99.9' is not the pin", "release-rust.yml"),
            ("a toolchain that is not a string", edit("v1-goldens.yml", literal, "toolchain: 1.100"), "toolchain 1.1 is not a string", "v1-goldens.yml"),
            ("no toolchain input", edit("release-rust.yml", f"        with:\n          {literal}\n", "", count=1),
             "has no toolchain input", "release-rust.yml"),
            ("an input this check does not read", edit("ci.yml", "components: clippy, rustfmt", "components: clippy, rustfmt\n          targets: x"),
             "with holds ['targets']", "ci.yml"),
            ("components that are not a string", edit("ci.yml", "components: clippy, rustfmt", "components: [clippy, rustfmt]"),
             "components ['clippy', 'rustfmt'] is not", "ci.yml"),
            ("components that splice a command", edit("ci.yml", "components: clippy, rustfmt",
                                                      "components: clippy,$(echo${IFS}nightly>rust/rust-toolchain)"),
             "components 'clippy,$(echo", "ci.yml"),
            ("an install that may fail quietly", edit("release-rust.yml", f"      - uses: {DT}", f"      - continue-on-error: true\n        uses: {DT}"),
             "carries ['continue-on-error']", "release-rust.yml"),
            ("an install into another RUSTUP_HOME", edit("v1-real.yml", f"        uses: {DT} # stable branch\n",
                                                         f"        uses: {DT} # stable branch\n        env:\n          RUSTUP_HOME: /tmp/x\n"),
             "carries ['env']", "v1-real.yml"),
            ("an install that never runs", both(edit("release-rust.yml", f"      - uses: {DT}", f"      - if: false\n        uses: {DT}"),
                                                edit("release-rust.yml", "      - name: the Rust toolchain that runs is the pinned one (release, commit, host), with no override, cargo config or toolchain file\n",
                                                     "      - name: the Rust toolchain that runs is the pinned one (release, commit, host), with no override, cargo config or toolchain file\n        if: false\n")),
             "step's if False is not one of the forms in use", "release-rust.yml"),
            ("fail-open: an if that is true on every leg",
             both(edit("v1-abi.yml", abi_if, "if: endsWith(join(fromJSON('[\"a\"]'), 'x' && matrix.binding == 'rust' && 'y'), 'a')\\1", regex=True),
                  edit("v1-abi.yml", abi_leg, abi_leg + go_leg)),
             "the dtolnay/rust-toolchain step's if 'endsWith(join(fromJSON(", "v1-abi.yml"),
            ("fail-open: an if that is true off the Rust legs",
             both(edit("v1-abi.yml", abi_if, "if: matrix.binding == 'rust' == false\\1", regex=True),
                  edit("v1-abi.yml", abi_leg, abi_leg + go_leg)),
             "the dtolnay/rust-toolchain step's if \"matrix.binding == 'rust' == false\" is not one", "v1-abi.yml"),
            ("an expression install whose if does not keep it to Rust legs",
             edit("v1.yml", "      - if: steps.gate.outputs.run == 'true' && matrix.binding == 'rust'\n        uses:",
                  "      - if: steps.runners.outputs.rust == 'true'\n        uses:"),
             "an expression toolchain step's if \"steps.runners.outputs.rust == 'true'\" is not one that keeps it to Rust legs", "v1.yml"),
            ("an expression with another stable version", edit("v1.yml", f"&& '{pin}' ||", "&& '1.99.9' ||"),
             "the toolchain expression installs 1.99.9, not the pin", "v1.yml"),
            ("fail-open: an expression mapping stable to nightly", edit("v1.yml", f"&& '{pin}' ||", "&& 'nightly' ||", count=2),
             "toolchain expression \"${{ matrix.toolchain == 'stable' && 'nightly'", "v1.yml"),
            ("an expression this check does not accept", edit("v1.yml", "matrix.toolchain == 'stable' &&", "matrix.binding == 'stable' &&"),
             "is not one this check accepts", "v1.yml"),
            ("two installs in a job", edit("release-rust.yml", rel_install,
                                           f"      - uses: {DT}\n        with:\n          {literal}\n" + rel_install),
             "2 dtolnay/rust-toolchain steps", "release-rust.yml"),
            ("a job that runs cargo with no install", steps("- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                                                            "- run: cd rust && cargo test --locked"),
             "names cargo, rustc or rustdoc, or asserts a toolchain, but has no dtolnay", "planted.yml"),
            ("a job that runs rustc with no install", steps("- run: rustc --edition 2021 x.rs"),
             "jobs.planted: names cargo, rustc or rustdoc, or asserts a toolchain, but has no dtolnay", "planted.yml"),
            ("rustdoc before the install", edit("release-rust.yml", "      - uses: " + DT + " # stable branch\n        with:\n          " + literal + "\n      - name: the Rust toolchain",
                                                 "      - run: rustdoc --version\n      - uses: " + DT + " # stable branch\n        with:\n          " + literal + "\n      - name: the Rust toolchain"),
             "names cargo, rustc or rustdoc before the dtolnay/rust-toolchain step", "release-rust.yml"),
            ("cargo before the install", edit("ci.yml", "      - uses: " + DT + " # stable branch\n        with:\n          toolchain: \"" + pin + "\"\n          components",
                                              "      - run: cd rust && cargo build --locked\n      - uses: " + DT + " # stable branch\n        with:\n          toolchain: \"" + pin + "\"\n          components"),
             "names cargo, rustc or rustdoc before the dtolnay/rust-toolchain step", "ci.yml"),
            ("no assertion after the install", edit("release-rust.yml",
                                                    "      - name: the Rust toolchain that runs is the pinned one (release, commit, host), with no override, cargo config or toolchain file\n        run: scripts/assert-rust-toolchain.sh stable\n", ""),
             "the step after the dtolnay/rust-toolchain step must be the assertion", "release-rust.yml"),
            ("fail-open: rustup mid-line between the install and the assertion", between("cd rust && rustup default nightly"),
             "and it runs 'cd rust && rustup default nightly'", "ci.yml"),
            ("fail-open: rustc +toolchain, quoted, between the install and the assertion", between('cd rust && cargo "+nightly" build'),
             "and it runs 'cd rust && cargo \"+nightly\" build'", "ci.yml"),
            ("fail-open: a bare toolchain file written between the install and the assertion", between("echo nightly > rust/rust-toolchain"),
             "and it runs 'echo nightly > rust/rust-toolchain'", "ci.yml"),
            ("an assertion under another if", edit("v1-goldens.yml", "        if: matrix.binding == 'rust'\n        run: scripts/assert-rust-toolchain.sh stable",
                                                   "        if: matrix.binding == 'go'\n        run: scripts/assert-rust-toolchain.sh stable"),
             "the assertion's if \"matrix.binding == 'go'\" is not the install's", "v1-goldens.yml"),
            ("an assertion for another leg", edit("release-rust.yml", "run: scripts/assert-rust-toolchain.sh stable", "run: scripts/assert-rust-toolchain.sh msrv"),
             "'run': 'scripts/assert-rust-toolchain.sh msrv'", "release-rust.yml"),
            ("a literal assertion on a leg expression", edit("v1-abi.yml", 'run: scripts/assert-rust-toolchain.sh "$RUST_LEG"',
                                                             "run: scripts/assert-rust-toolchain.sh stable"),
             "is not exactly `run: scripts/assert-rust-toolchain.sh \"$RUST_LEG\"` with env", "v1-abi.yml"),
            ("an assertion whose failure is ignored", edit("release-rust.yml", "        run: scripts/assert-rust-toolchain.sh stable\n",
                                                           "        continue-on-error: true\n        run: scripts/assert-rust-toolchain.sh stable\n"),
             "'continue-on-error': True", "release-rust.yml"),
            ("an assertion that cannot fail", edit("release-rust.yml", "run: scripts/assert-rust-toolchain.sh stable",
                                                   "run: scripts/assert-rust-toolchain.sh stable || true"),
             "scripts/assert-rust-toolchain.sh stable || true", "release-rust.yml"),
            ("an assertion away from its install", steps("- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                                                         f"- uses: {DT}", "  with:", f"    {literal}", assert_stable.rstrip("\n"),
                                                         "- run: echo",
                                                         "- run: scripts/assert-rust-toolchain.sh stable"),
             "an assertion step that is not the step right after", "planted.yml"),
            ("no Rust job at all", only(PLANTED.format(steps="      - run: echo hi\n")), "no Rust job found", "workflows"),
            ("the assertion script without its pin", lambda d: (d / ASSERT_SCRIPT).write_text("#!/bin/sh\n", encoding="utf-8"),
             "no single STABLE_VERSION=X.Y.Z line", ASSERT_SCRIPT),
            ("rust/Cargo.toml without rust-version",
             lambda d: (d / "rust" / "Cargo.toml").write_text(
                 re.sub(r"(?m)^rust-version\s*=.*\n", "", (d / "rust" / "Cargo.toml").read_text(encoding="utf-8")), encoding="utf-8"),
             "no rust-version line", "rust/Cargo.toml"),
            # -- legs
            ("a nightly leg", edit("v1-abi.yml", "{binding: rust, toolchain: stable,", "{binding: rust, toolchain: nightly,"),
             "matrix leg toolchain 'nightly' is not", "v1-abi.yml"),
            ("a stable leg in capitals", edit("v1-abi.yml", "{binding: rust, toolchain: stable,", "{binding: rust, toolchain: Stable,"),
             "matrix leg toolchain 'Stable' is not", "v1-abi.yml"),
            ("a MAJOR.MINOR leg other than rust-version", edit("v1.yml", f'toolchain: "{minimum}"', 'toolchain: "1.60"'),
             "matrix leg toolchain '1.60' is not", "v1.yml"),
            ("a Rust leg spelled RUST", edit("v1-abi.yml", abi_leg, abi_leg + "          - {binding: RUST, toolchain: beta, os: linux-amd64, runner: ubuntu-latest}\n"),
             "matrix leg toolchain 'beta' is not", "v1-abi.yml"),
            ("a leg built by an expression", edit("v1-abi.yml", abi_leg, abi_leg + "          - {binding: \"${{ 'rust' }}\", toolchain: nightly}\n"),
             "a leg holds an expression", "v1-abi.yml"),
            ("a leg's keys in two cases", edit("v1-abi.yml", abi_leg, abi_leg + "          - {binding: go, Binding: rust, toolchain: nightly}\n"),
             "two of the leg's keys differ only in case", "v1-abi.yml"),
            ("an include entry that is an expression", edit("v1-abi.yml", abi_leg, abi_leg + "          - ${{ fromJSON('{\"binding\":\"rust\"}') }}\n"),
             "]: is not a mapping", "v1-abi.yml"),
            ("an msrv leg under the stable-only expression",
             edit("v1.yml", r"(- binding: rust\n\s*toolchain: )stable\b", r"\1msrv", regex=True),
             "matrix leg 'msrv' is not mapped by this expression", "v1.yml"),
            ("a list-form matrix axis",
             edit("v1.yml", r"(?m)^([ ]*)matrix:\n([ ]*)include:", r"\1matrix:\n\2toolchain: [stable, nightly]\n\2include:", regex=True),
             "only an include list is read", "v1.yml"),
            ("an exclude beside the include", edit("v1-abi.yml", abi_leg, abi_leg + "        exclude:\n          - {binding: go}\n"),
             "the job's matrix is ['exclude', 'include']", "v1-abi.yml"),
            ("a leg without a binding", edit("v1-abi.yml", abi_leg, abi_leg + "          - {toolchain: nightly}\n"),
             "has no binding string", "v1-abi.yml"),
            ("an include that is not a list", write(".github/workflows/planted.yml", MATRIX_JOB.format(
                matrix="        include: ${{ fromJSON(x) }}", dt=DT, tc=stable_expr)), "include is not a list", "planted.yml"),
            ("no Rust leg", write(".github/workflows/planted.yml", MATRIX_JOB.format(
                matrix="        include:\n          - {binding: go, toolchain: stable}", dt=DT, tc=stable_expr)),
             "no Rust leg in the job's matrix", "planted.yml"),
            ("a literal install that skips the Rust legs", both(
                edit("v1-goldens.yml", "      - if: matrix.binding == 'rust'\n        uses:", "      - if: matrix.binding == 'rust' == false\n        uses:"),
                edit("v1-goldens.yml", "        if: matrix.binding == 'rust'\n        run: scripts/assert-rust-toolchain.sh stable",
                     "        if: matrix.binding == 'rust' == false\n        run: scripts/assert-rust-toolchain.sh stable")),
             "the dtolnay/rust-toolchain step's if \"matrix.binding == 'rust' == false\" is not one of the forms in use", "v1-goldens.yml"),
            ("an assertion with no install", steps("- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                                                   "- run: scripts/assert-rust-toolchain.sh stable"),
             "or asserts a toolchain, but has no dtolnay", "planted.yml"),
            ("an assertion-like step after the assertion", edit("release-rust.yml", "        run: scripts/assert-rust-toolchain.sh stable\n",
                                                                "        run: scripts/assert-rust-toolchain.sh stable\n      - run: true && scripts/assert-rust-toolchain.sh stable\n"),
             "an assertion step that is not the step right after", "release-rust.yml"),
            ("a leg with an expression for a key", edit("v1-abi.yml", abi_leg, abi_leg + "          - {binding: go, \"${{ 'toolchain' }}\": x}\n"),
             "include[12]: a leg holds an expression", "v1-abi.yml"),
            ("a local action spelled with ./", both(write(".github/actions/setup/action.yml", composite.format(step="run: echo hi")),
                                                    steps("- uses: ./.github/actions/./setup")),
             "local uses './.github/actions/./setup' is not a plain path", "planted.yml"),
            ("a composite action whose steps are not a list", write(".github/actions/setup/action.yml", "name: s\nruns:\n  using: composite\n  steps: x\n"),
             "actions/setup/action.yml runs: steps is not a list", "actions/setup/action.yml"),
            ("a local reusable workflow spelled with ./", write(".github/workflows/planted.yml", "on: push\njobs:\n  planted:\n    uses: ./.github/workflows/./v1.yml\n"),
             "calls the workflow './.github/workflows/./v1.yml'", "planted.yml"),
            ("a local reusable workflow that is not there", write(".github/workflows/planted.yml", "on: push\njobs:\n  planted:\n    uses: ./.github/workflows/missing.yml\n"),
             "calls the workflow './.github/workflows/missing.yml'", "planted.yml"),
            ("a local reusable workflow in a subfolder this check does not read",
             both(write(".github/workflows/sub/x.yml", PLANTED.format(steps=f"      - uses: {DT}\n        with:\n          toolchain: nightly\n")),
                  write(".github/workflows/planted.yml", "on: push\njobs:\n  planted:\n    uses: ./.github/workflows/sub/x.yml\n")),
             "calls the workflow './.github/workflows/sub/x.yml'", "planted.yml"),
            ("a floating install in a .yaml workflow",
             write(".github/workflows/planted.yaml", PLANTED.format(steps=f"      - uses: {DT}\n        with:\n          toolchain: beta\n"
                                                                          f"      {assert_stable}")),
             "toolchain 'beta' is not the exact pin", "planted.yaml"),
            ("the assertion script with two pins", lambda d: (d / ASSERT_SCRIPT).write_text(
                (d / ASSERT_SCRIPT).read_text(encoding="utf-8") + "STABLE_VERSION=1.99.9\n", encoding="utf-8"),
             "no single STABLE_VERSION=X.Y.Z line", ASSERT_SCRIPT),
            # -- cargo-audit
            ("cargo-audit unpinned", edit("ci.yml", audit_line, "cargo install cargo-audit --locked"),
             "a run that mentions cargo-audit or runs cargo audit is not exactly", "ci.yml"),
            ("the cargo-audit pin in a comment", edit("ci.yml", audit_line, 'cargo install cargo-audit --locked  # --version "=0.23.0"'),
             "'cargo install cargo-audit --locked  # --version", "ci.yml"),
            ("the cargo-audit install continued onto a second line",
             edit("ci.yml", audit_line, audit_line + " \\\n            --git https://example.invalid/x"),
             "--locked --version \"=0.23.0\" \\\\\\n", "ci.yml"),
            ("fail-open: the pinned install, then a forced reinstall",
             edit("ci.yml", audit_line, audit_line + " && cargo install cargo-audit --locked --force"),
             "&& cargo install cargo-audit --locked --force", "ci.yml"),
            ("fail-open: the audit run, then a forced reinstall",
             edit("ci.yml", AUDIT_RUN, AUDIT_RUN + "; cargo install cargo-audit --locked --force"),
             "audit; cargo install cargo-audit --locked --force", "ci.yml"),
            ("cargo audit as a subcommand", steps(f"- uses: {DT}", "  with:", f"    {literal}", assert_stable.rstrip("\n"),
                                                  "- run: cd rust && cargo audit"),
             "'cd rust && cargo audit'", "planted.yml"),
            ("the cargo-audit step with an env", edit("ci.yml", "        id: cargo-audit\n",
                                                      "        id: cargo-audit\n        env:\n          CARGO_INSTALL_ROOT: /tmp/x\n"),
             "the cargo-audit step carries ['env']", "ci.yml"),
            ("cargo-audit handed to an action", steps("- uses: taiki-e/install-action@" + "0" * 40, "  with:", "    tool: cargo-audit"),
             "hands cargo-audit to an action", "planted.yml"),
            ("no cargo-audit install", edit("ci.yml", f"          {audit_line}\n          {audit_assert}\n          {AUDIT_RUN}\n", "          echo none\n"),
             "no cargo-audit install found", "workflows"),
            ("the cargo-audit assertion missing", edit("ci.yml", f"          {audit_assert}\n", ""),
             "has no `scripts/assert-rust-toolchain.sh --cargo-audit \"0.23.0\"` line between the install and the audit run", "ci.yml"),
            ("the cargo-audit assertion for another version", edit("ci.yml", audit_assert, AUDIT_ASSERT.format("0.22.0")),
             "the cargo-audit assertion asks for 0.22.0, but the install pins 0.23.0", "ci.yml"),
            ("the cargo-audit assertion after the audit run",
             edit("ci.yml", f"          {audit_assert}\n          {AUDIT_RUN}\n", f"          {AUDIT_RUN}\n          {audit_assert}\n"),
             "comes after the audit run, not before it", "ci.yml"),
            ("two cargo-audit versions", steps(f'- run: |\n          cargo install cargo-audit --locked --version "=0.22.0"\n          {AUDIT_ASSERT.format("0.22.0")}\n          {AUDIT_RUN}'),
             "cargo-audit installs at", "workflows"),
            ("a run that is not a string", steps("- run: [a]"), "run is not a string", "planted.yml"),
            # -- files
            ("a toolchain file in the tree", write("rust/rust-toolchain.toml", '[toolchain]\nchannel = "nightly"\n'),
             "rust/rust-toolchain.toml: a toolchain file", "rust/rust-toolchain.toml"),
            ("a toolchain file in another case", write("examples/rust/Rust-Toolchain", "nightly\n"),
             "examples/rust/Rust-Toolchain: a toolchain file", "Rust-Toolchain"),
            ("a cargo config", write("rust/.cargo/config.toml", '[build]\nrustc = "/x"\n'),
             "rust/.cargo/config.toml: a cargo config", "rust/.cargo/config.toml"),
            ("a cargo config under its old name, in another case", write(".Cargo/Config", "[install]\nroot = '/tmp/x'\n"),
             ".Cargo/Config: a cargo config", ".Cargo/Config"),
            ("a .cargo that is a link", link("rust/.cargo", "/tmp", True), "rust/.cargo: a .cargo that is a file or a link", "rust/.cargo"),
            ("a repository whose files cannot be listed", write(".git", "gitdir: /nonexistent\n"),
             "the repository's files cannot be listed", "cannot be listed"),
        ]
        bad = 0
        for name, plant, needle, where in plants:
            copy = work / "plant"
            if copy.exists():
                shutil.rmtree(copy)
            shutil.copytree(base, copy, symlinks=True)
            plant(copy)
            errors, _ = check(copy / ".github" / "workflows", copy)
            hit = [e for e in errors if needle in e and where in e]
            if hit:
                print(f"selftest: caught {name!r}: {hit[0][:220]}")
            else:
                print(f"selftest FAIL: {name!r} was not refused with {needle!r} naming {where}: {errors}")
                bad += 1

        # A toolchain file is found through git in a work tree too, untracked
        # but not ignored; an ignored one is not in a checkout, so not listed.
        repo = work / "repo"
        shutil.copytree(base, repo, symlinks=True)
        (repo / "rust-toolchain").write_text("1.99.9\n", encoding="utf-8")
        (repo / "ignored").mkdir()
        (repo / "ignored" / "rust-toolchain").write_text("1.99.9\n", encoding="utf-8")
        (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
        init = subprocess.run(["git", "init", "-q", str(repo)], capture_output=True)
        found = [n for n in repository_files(repo) if Path(n).name.casefold() in TOOLCHAIN_FILES] if init.returncode == 0 else []
        if found == ["rust-toolchain"] and (repo / ".git").is_dir():
            print("selftest: caught 'a toolchain file in a git work tree': rust-toolchain")
        else:
            print(f"selftest FAIL: a toolchain file in a git work tree was not found through git: {found} {init.stderr!r}")
            bad += 1

        # Controls: the same meaning in another YAML spelling, and a pinned
        # local composite action with no Rust step, are accepted.
        for what, accepted in [
            ("an anchored flow-style with", edit("v1-goldens.yml", f"        with:\n          {literal}\n", f"        with: &w {{toolchain: \"{pin}\"}}\n")),
            ("a local composite action without a Rust step, used by a job",
             both(write(".github/actions/setup/action.yml", composite.format(step="uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1")),
                  steps("- uses: ./.github/actions/setup"))),
            ("a job whose matrix names rust-version as a leg", write(".github/workflows/planted.yml", MATRIX_JOB.format(
                matrix=rust_leg + f"\n          - {{binding: rust, toolchain: \"{minimum}\"}}", dt=DT, tc=stable_expr))),
        ]:
            copy = work / "plant"
            shutil.rmtree(copy)
            shutil.copytree(base, copy, symlinks=True)
            accepted(copy)
            errors, _ = check(copy / ".github" / "workflows", copy)
            if errors:
                print(f"selftest FAIL: {what} was refused: {errors}")
                bad += 1
            else:
                print(f"selftest: accepted {what!r}")
        if bad:
            return 1
        print(f"selftest: all {len(plants) + 1} planted faults were refused with their own messages, "
              "three controls are accepted, and the unplanted copy passes")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--selftest", action="store_true", help="plant faults in a copy and require each to fail")
    ap.add_argument("--dir", default=str(ROOT / ".github" / "workflows"), help="the workflows folder")
    ap.add_argument("--root", default=str(ROOT), help="the repository: the assertion script, rust/Cargo.toml, its files")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    errors, c = check(args.dir, Path(args.root))
    for e in errors:
        print(f"FAIL {e}")
    if errors:
        print(f"check-rust-toolchain-pin: {len(errors)} violation(s)")
        return 1
    print(
        f"check-rust-toolchain-pin: ok; {c.rust_jobs} Rust jobs install {c.stable} (the pin {ASSERT_SCRIPT} asserts) "
        "and assert it in the step right after, under the install's if; matrix legs read; every action allowlisted "
        f"or local and composite; cargo-audit pinned at {next(iter(c.audits))}; no toolchain file or cargo config in the repository"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
