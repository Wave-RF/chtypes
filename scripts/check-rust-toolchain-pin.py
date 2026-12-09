#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml==6.0.4"]
# ///
r"""check-rust-toolchain-pin.py: CI installs the Rust toolchain and cargo-audit
by exact version, never by a floating channel name.

    uv run scripts/check-rust-toolchain-pin.py             check .github/workflows and .github/actions
    uv run scripts/check-rust-toolchain-pin.py --selftest  plant each fault below in a copy and
                                                           require its own message

The workflows (.github/workflows/*.yml and *.yaml) and the composite actions
(.github/actions/**/action.yml and action.yaml) are parsed as YAML, with the
parser pinned above (a key that appears twice in one mapping is refused), and
only the forms in use today are accepted. Anything else is refused rather than
read a second way:

  - An action whose name speaks of Rust, cargo, rustup or a toolchain is
    dtolnay/rust-toolchain or rust-lang/crates-io-auth-action at a full commit
    SHA (a local action or workflow under ./.github/ is read here instead),
    and no job runs in a Rust container image.
  - Every dtolnay/rust-toolchain step has a `toolchain` input, and its `with`
    holds nothing but `toolchain` and `components`. A literal toolchain is an
    exact X.Y.Z, or exactly rust-version from rust/Cargo.toml. An expression is
    one of EXPRESSIONS below, character for character, and only in a job.
  - For an expression, the step's `if` keeps it to `matrix.binding == 'rust'`,
    the job's matrix is an include list and nothing else, every Rust leg names
    `stable`, `msrv`, an exact X.Y.Z or rust-version itself, and `msrv` appears only under the
    expression that maps it to the job's `msrv` step, which must come before
    the install and read rust-version exactly as MSRV_RUN does.
  - One X.Y.Z is installed for the stable role across every workflow and
    action: literals, expressions and matrix legs together.
  - No `run:` uses rustup, names RUSTUP_TOOLCHAIN, overrides the toolchain with
    `cargo +X` (or rustc, rustdoc), or names a toolchain file, and no mapping
    sets RUSTUP_TOOLCHAIN.
  - No rust-toolchain or rust-toolchain.toml file is in the repository. One
    would override every install inside the tree, the msrv leg's included
    (dtolnay/rust-toolchain sets rustup's default, which a toolchain file
    outranks), while a cargo run outside the tree (a tool installed from a
    temporary directory, the release check's consumer project) would still
    take the installed default: the inputs checked here pin both.
  - Every `run:` line that mentions cargo-audit is exactly
    `cargo install cargo-audit --locked --version "=X.Y.Z"` or the audit run,
    AUDIT_RUN, with no line continuation into or out of it; comments are not
    stripped first, so a pin that only a comment carries is refused. No action
    is handed cargo-audit, there is at least one install, and every install
    names the same version.

Raising a pin is a one-line change per use, and this check holds the uses
consistent. The exit code is the verdict: 0 only when the check passed (or, for
--selftest, when every planted fault was refused with its own message and the
unplanted copy passed).
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SHA = r"[0-9a-f]{40}"
TOOLCHAIN_ACTION = re.compile(rf"dtolnay/rust-toolchain@{SHA}")
RUST_ACTIONS = (TOOLCHAIN_ACTION, re.compile(rf"rust-lang/crates-io-auth-action@{SHA}"))
RUSTISH = re.compile(r"rust|cargo|toolchain", re.IGNORECASE)
FULL = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
WITH_KEYS = {"toolchain", "components"}
TOOLCHAIN_FILES = ("rust-toolchain", "rust-toolchain.toml")
LOCAL = ("./.github/actions/", "./.github/workflows/")  # read here, so their names are not judged

# The toolchain expressions in use today, with {stable} for the stable pin.
# `stable` maps the label to the pin; `msrv` also maps `msrv` to the version
# the job's msrv step reads from rust/Cargo.toml.
EXPRESSIONS = {
    "stable": "${{ matrix.toolchain == 'stable' && '{stable}' || matrix.toolchain }}",
    "msrv": "${{ matrix.toolchain == 'msrv' && steps.msrv.outputs.version || "
    "matrix.toolchain == 'stable' && '{stable}' || matrix.toolchain }}",
}
EXPRESSION_PATTERNS = {
    kind: re.compile(re.escape(text).replace(re.escape("{stable}"), "([0-9]+\\.[0-9]+\\.[0-9]+)"))
    for kind, text in EXPRESSIONS.items()
}
# The msrv step's run, exactly: rust-version from rust/Cargo.toml, or a failure.
MSRV_RUN = (
    "v=\"$(grep -oE '^rust-version[[:space:]]*=[[:space:]]*\"[0-9]+\\.[0-9]+\"' rust/Cargo.toml"
    " | grep -oE '[0-9]+\\.[0-9]+')\"\n"
    'if [ -z "$v" ]; then\n'
    '  echo "::error::could not read rust-version from rust/Cargo.toml"\n'
    "  exit 1\n"
    "fi\n"
    'echo "version=$v" >> "$GITHUB_OUTPUT"\n'
)
AUDIT_INSTALL = re.compile(r'cargo install cargo-audit --locked --version "=([0-9]+\.[0-9]+\.[0-9]+)"')
AUDIT_RUN = 'cd rust && "$HOME/.cargo/bin/cargo-audit" audit'
RUN_RULES = (
    (re.compile(r"\brustup\b"), "uses rustup, which installs or selects a toolchain"),
    (re.compile(r"RUSTUP_TOOLCHAIN"), "names RUSTUP_TOOLCHAIN, which overrides the installed toolchain"),
    (re.compile(r"\b(cargo|rustc|rustdoc)\s+[\"']?\+"), "overrides the toolchain with +<toolchain>"),
    (re.compile(r"\b(?<!assert-)rust-toolchain(\.toml)?\b(?!-)"), "names a toolchain file, which overrides the installed toolchain"),
)


class Loader(yaml.SafeLoader):
    """PyYAML's safe loader, refusing a key that appears twice in one mapping
    (PyYAML keeps the last one silently)."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = []
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue
                key = self.construct_object(key_node, deep=True)
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"the key {key!r} appears twice in one mapping", key_node.start_mark
                    )
                seen.append(key)
        return super().construct_mapping(node, deep=deep)


def msrv(root):
    """rust-version from root's rust/Cargo.toml, MAJOR.MINOR, or None."""
    try:
        text = (Path(root) / "rust" / "Cargo.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'(?m)^rust-version\s*=\s*"([0-9]+\.[0-9]+)"', text)
    return m.group(1) if m else None


def toolchain_files(root):
    """Every rust-toolchain or rust-toolchain.toml in the repository at root,
    relative; the git work tree's files (tracked, and untracked but not
    ignored) when root is one, else every file under root."""
    root = Path(root)
    if (root / ".git").exists():
        r = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
        )
        if r.returncode != 0:
            raise OSError(f"git ls-files failed: {r.stderr.decode(errors='replace').strip()}")
        names = [n for n in r.stdout.decode("utf-8", errors="replace").split("\0") if n]
    else:
        names = [os.path.relpath(os.path.join(d, f), root) for d, _, files in os.walk(root) for f in files]
    return sorted(n for n in names if Path(n).name in TOOLCHAIN_FILES)


def strings_in(value):
    """Every string inside a YAML value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings_in(k)
            yield from strings_in(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings_in(v)


def keys_in(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from keys_in(v)
    elif isinstance(value, list):
        for v in value:
            yield from keys_in(v)


class Checker:
    def __init__(self, minimum):
        self.minimum = minimum
        self.errors = []
        self.stable = {}
        self.steps = 0
        self.audits = {}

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
        for key in keys_in(doc):
            if isinstance(key, str) and key.upper() == "RUSTUP_TOOLCHAIN":
                self.fail(f"{rel}: sets RUSTUP_TOOLCHAIN in a mapping, which overrides the installed toolchain")
        return doc

    def image(self, where, image):
        if isinstance(image, dict):
            image = image.get("image")
        if not isinstance(image, str) or RUSTISH.search(image):
            self.fail(f"{where}: the container image {image!r} brings its own Rust toolchain, or cannot be read")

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
                self.uses(where, job["uses"])
            if "container" in job:
                self.image(where, job["container"])
            services = job.get("services") or {}
            for name, service in (services.items() if isinstance(services, dict) else [("services", services)]):
                self.image(f"{where}.services.{name}", service)
            self.steps_of(where, job.get("steps", []), job)

    def action(self, rel, doc):
        runs = doc.get("runs")
        if not isinstance(runs, dict):
            self.fail(f"{rel}: runs is not a mapping")
            return
        if "image" in runs:
            self.image(f"{rel} runs", runs["image"])
        self.steps_of(f"{rel} runs", runs.get("steps", []), None)

    def steps_of(self, where, steps, job):
        if not isinstance(steps, list):
            self.fail(f"{where}: steps is not a list")
            return
        for i, step in enumerate(steps):
            self.step(f"{where}.steps[{i}]", step, i, steps, job)

    def uses(self, where, uses):
        if not isinstance(uses, str):
            self.fail(f"{where}: uses is not a string: {uses!r}")
            return False
        if not uses.startswith(LOCAL) and RUSTISH.search(uses) and not any(p.fullmatch(uses) for p in RUST_ACTIONS):
            self.fail(
                f"{where}: uses {uses!r}, not dtolnay/rust-toolchain@<sha> or rust-lang/crates-io-auth-action@<sha>"
            )
        return True

    def step(self, where, step, index, steps, job):
        if not isinstance(step, dict):
            self.fail(f"{where}: a step that is not a mapping")
            return
        if "uses" in step:
            if any("cargo-audit" in s for s in strings_in(step.get("with"))):
                self.fail(f"{where}: hands cargo-audit to an action, whose version this check cannot see")
            if self.uses(where, step["uses"]) and TOOLCHAIN_ACTION.fullmatch(step["uses"]):
                self.toolchain_step(where, step, index, steps, job)
        if "run" in step:
            run = step["run"]
            if not isinstance(run, str):
                self.fail(f"{where}: run is not a string")
            else:
                self.run(where, run)

    def toolchain_step(self, where, step, index, steps, job):
        self.steps += 1
        inputs = step.get("with")
        if not isinstance(inputs, dict) or "toolchain" not in inputs:
            self.fail(f"{where}: dtolnay/rust-toolchain step has no toolchain input")
            return
        extra = sorted(set(inputs) - WITH_KEYS)
        if extra:
            self.fail(f"{where}: with holds {extra}, which this check does not read")
        if "components" in inputs and not isinstance(inputs["components"], str):
            self.fail(f"{where}: components is not a string: {inputs['components']!r}")
        value = inputs["toolchain"]
        if not isinstance(value, str):
            self.fail(f"{where}: toolchain {value!r} is not a string (quote a version)")
        elif "${{" in value:
            kind, version = None, None
            for k, pattern in EXPRESSION_PATTERNS.items():
                m = pattern.fullmatch(value)
                if m:
                    kind, version = k, m.group(1)
            if kind is None:
                self.fail(f"{where}: toolchain expression {value!r} is not one this check accepts")
            elif job is None:
                self.fail(f"{where}: an expression toolchain outside a job's matrix")
            else:
                self.stable.setdefault(version, []).append(where)
                self.matrix(where, kind, step, index, steps, job)
        elif FULL.fullmatch(value):
            self.stable.setdefault(value, []).append(where)
        elif value != self.minimum:
            self.fail(
                f"{where}: toolchain {value!r} is neither an exact X.Y.Z version nor rust-version "
                f"{self.minimum} from rust/Cargo.toml"
            )

    def matrix(self, where, kind, step, index, steps, job):
        cond = step.get("if")
        if not (
            isinstance(cond, str)
            and "||" not in cond
            and not re.search(r"[()!]", cond)
            and "matrix.binding == 'rust'" in [part.strip() for part in cond.split("&&")]
        ):
            self.fail(f"{where}: an expression toolchain step's if {cond!r} does not keep it to matrix.binding == 'rust'")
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
            binding = entry.get("binding")
            if not isinstance(binding, str):
                self.fail(f"{at}: has no binding string, so its leg cannot be attributed")
                continue
            if binding != "rust":
                continue
            legs += 1
            label = entry.get("toolchain")
            if label == "stable":
                continue
            if label == "msrv":
                if kind != "msrv":
                    self.fail(f"{at}: matrix leg 'msrv' is not mapped by this expression")
                continue
            if isinstance(label, str) and FULL.fullmatch(label):
                self.stable.setdefault(label, []).append(at)
                continue
            if label == self.minimum:
                continue  # rust-version itself, as a literal leg
            self.fail(f"{at}: matrix leg {label!r} reaches the install as it is, not as an exact version")
        if legs == 0:
            self.fail(f"{where}: no Rust leg in the job's matrix, so its labels cannot be checked")
        if kind == "msrv":
            found = [j for j, s in enumerate(steps) if isinstance(s, dict) and s.get("id") == "msrv"]
            if len(found) != 1 or found[0] > index or steps[found[0]].get("run") != MSRV_RUN:
                self.fail(f"{where}: the msrv step is not the one step before the install that reads rust-version")

    def run(self, where, run):
        for pattern, why in RUN_RULES:
            if pattern.search(run):
                self.fail(f"{where}: run {why}")
        lines = run.split("\n")
        for n, line in enumerate(lines):
            if "cargo-audit" not in line:
                continue
            text = line.strip()
            if text.endswith("\\") or (n > 0 and lines[n - 1].rstrip().endswith("\\")):
                self.fail(f"{where}: run line {text!r} mentions cargo-audit and continues, or is continued from, another line")
                continue
            m = AUDIT_INSTALL.fullmatch(text)
            if m:
                self.audits.setdefault(m.group(1), []).append(where)
            elif text != AUDIT_RUN:
                self.fail(
                    f'{where}: run line {text!r} mentions cargo-audit but is not exactly '
                    f'`cargo install cargo-audit --locked --version "=X.Y.Z"` or `{AUDIT_RUN}`'
                )


def check(workflows, root=ROOT):
    """Failure messages for the workflows folder (and the actions folder beside
    it), with rust/Cargo.toml and the toolchain files read from root, and the
    stable-role versions found."""
    workflows = Path(workflows)
    github = workflows.parent
    minimum = msrv(root)
    c = Checker(minimum)
    if minimum is None:
        c.fail("rust/Cargo.toml: no rust-version line")
    if not workflows.is_dir():
        c.fail(f"{workflows}: is not a folder")
    files = sorted(workflows.glob("*.yml")) + sorted(workflows.glob("*.yaml"))
    for path in files:
        rel = path.relative_to(github).as_posix()
        doc = c.document(rel, path)
        if doc is not None:
            c.workflow(rel, doc)
    actions = github / "actions"
    if actions.is_dir():
        for path in sorted(p for p in actions.rglob("*") if p.name in ("action.yml", "action.yaml")):
            rel = path.relative_to(github).as_posix()
            doc = c.document(rel, path)
            if doc is not None:
                c.action(rel, doc)
    try:
        for name in toolchain_files(root):
            c.fail(
                f"{name}: a toolchain file overrides every install inside the tree, the msrv leg's included; "
                "pin the dtolnay/rust-toolchain inputs instead"
            )
    except OSError as e:
        c.fail(f"{root}: the repository's files cannot be listed for toolchain files: {e}")
    if c.steps == 0:
        c.fail(f"{workflows}: no dtolnay/rust-toolchain step found, so the check would verify nothing")
    if not c.audits:
        c.fail(f"{workflows}: no cargo-audit install found, so its pin is not checked")
    if len(c.audits) > 1:
        c.fail(f"{workflows}: cargo-audit installs at {sorted(c.audits)}; one version in all")
    if c.steps and not c.stable:
        c.fail(f"{workflows}: no exact version is installed for the stable role anywhere")
    if len(c.stable) > 1:
        for version, places in sorted(c.stable.items()):
            c.fail(f"{places[0]}: stable role installs {version} ({len(places)} uses); {len(c.stable)} versions in all")
    return c.errors, sorted(c.stable)


# ------------------------------------------------------------------ selftest

EXPRESSION_JOB = """on: push
jobs:
  planted:
    runs-on: x
    strategy:
      matrix:
{matrix}
    steps:
{before}      - if: {cond}
        uses: {dt}
        with:
          toolchain: {tc}
{after}"""

PLANTED = """on: push
jobs:
  planted:
    runs-on: ubuntu-latest
    steps:
{steps}"""


def selftest():
    work = Path(tempfile.mkdtemp(prefix="rust-pin-selftest-"))
    try:
        base = work / "base"
        shutil.copytree(ROOT / ".github" / "workflows", base / ".github" / "workflows")
        if (ROOT / ".github" / "actions").is_dir():
            shutil.copytree(ROOT / ".github" / "actions", base / ".github" / "actions")
        (base / "rust").mkdir()
        shutil.copy(ROOT / "rust" / "Cargo.toml", base / "rust" / "Cargo.toml")
        errors, stable = check(base / ".github" / "workflows", base)
        if errors or len(stable) != 1:
            print("selftest FAIL: the unplanted copy does not pass:\n  " + "\n  ".join(errors))
            return 1
        pin = stable[0]
        minimum = msrv(base)
        installs = AUDIT_INSTALL.findall((base / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
        if len(installs) != 1:
            print(f"selftest FAIL: ci.yml should hold one cargo-audit install to plant on, not {installs}")
            return 1
        audit_line = f'cargo install cargo-audit --locked --version "={installs[0]}"'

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

        def only(text):
            def plant(d):
                for p in (d / ".github" / "workflows").iterdir():
                    p.unlink()
                write(".github/workflows/only.yml", text)(d)
            return plant

        dt = "dtolnay/rust-toolchain@6bed0761d98439e5a578e2877258200ad565ba87"
        literal = f'toolchain: "{pin}"'
        t1 = EXPRESSIONS["stable"].replace("{stable}", pin)
        composite = "name: setup-rust\nruns:\n  using: composite\n  steps:\n    - uses: {dt}\n      with:\n        toolchain: {tc}\n"

        def expression_job(matrix, tc=None, cond="matrix.binding == 'rust'", before="", after=""):
            return write(".github/workflows/planted.yml", EXPRESSION_JOB.format(
                matrix=matrix, cond=cond, dt=dt, tc=tc or t1, before=before, after=after))

        rust_leg = "        include:\n          - {binding: rust, toolchain: stable}"
        t2 = EXPRESSIONS["msrv"].replace("{stable}", pin)
        msrv_step = "      - id: msrv\n        run: |\n" + "".join(f"          {line}\n" for line in MSRV_RUN.splitlines())

        plants = [
            ("a literal floating channel", edit("v1-goldens.yml", literal, "toolchain: nightly"),
             "is neither an exact X.Y.Z version nor rust-version", "v1-goldens.yml"),
            ("a MAJOR.MINOR literal other than rust-version", edit("release-rust.yml", literal, 'toolchain: "1.99"'),
             "'1.99' is neither an exact X.Y.Z version", "release-rust.yml"),
            ("no toolchain input", edit("release-rust.yml", f"        with:\n          {literal}\n", ""),
             "has no toolchain input", "release-rust.yml"),
            ("an input this check does not read", edit("ci.yml", "components: clippy, rustfmt", "components: clippy, rustfmt\n          targets: x"),
             "with holds ['targets']", "ci.yml"),
            ("components that are not a string", edit("ci.yml", "components: clippy, rustfmt", "components: [clippy, rustfmt]"),
             "components is not a string", "ci.yml"),
            ("a toolchain that is not a string", edit("v1-goldens.yml", literal, f"toolchain: {minimum}"),
             "is not a string", "v1-goldens.yml"),
            ("the action in another case", edit("v1-goldens.yml", "uses: dtolnay/", "uses: DTolnay/"),
             "not dtolnay/rust-toolchain@<sha>", "v1-goldens.yml"),
            ("the action at a branch, not a SHA", edit("v1-real.yml", dt, "dtolnay/rust-toolchain@stable"),
             "not dtolnay/rust-toolchain@<sha>", "v1-real.yml"),
            ("another toolchain action", steps("- uses: actions-rs/toolchain@v1"),
             "not dtolnay/rust-toolchain@<sha>", "planted.yml"),
            ("a local action outside .github that this check does not read", steps("- uses: ./tools/setup-rust"),
             "not dtolnay/rust-toolchain@<sha>", "planted.yml"),
            ("a job-level reusable workflow about Rust",
             write(".github/workflows/planted.yml", "on: push\njobs:\n  planted:\n    uses: someone/rust-tools/.github/workflows/x.yml@v1\n"),
             "not dtolnay/rust-toolchain@<sha>", "planted.yml"),
            ("uses that is not a string", steps("- uses: [a]"), "uses is not a string", "planted.yml"),
            ("a Rust container image",
             write(".github/workflows/planted.yml", "on: push\njobs:\n  planted:\n    runs-on: x\n    container: rust:latest\n    steps: []\n"),
             "brings its own Rust toolchain", "planted.yml"),
            ("a Rust service image",
             write(".github/workflows/planted.yml",
                   "on: push\njobs:\n  planted:\n    runs-on: x\n    services:\n      r:\n        image: rust:1\n    steps: []\n"),
             "brings its own Rust toolchain", "planted.yml"),
            ("a Rust image in a docker action", write(".github/actions/r/action.yml", "name: r\nruns:\n  using: docker\n  image: docker://rust:1\n"),
             "brings its own Rust toolchain", "actions/r/action.yml"),
            ("a composite action installing nightly",
             write(".github/actions/setup-rust/action.yml", composite.format(dt=dt, tc="nightly")),
             "is neither an exact X.Y.Z version", "actions/setup-rust/action.yml"),
            ("an expression in a composite action",
             write(".github/actions/setup-rust/action.yml", composite.format(dt=dt, tc=t1)),
             "an expression toolchain outside a job's matrix", "actions/setup-rust/action.yml"),
            ("an action whose runs is not a mapping", write(".github/actions/x/action.yaml", "name: x\nruns: composite\n"),
             "runs is not a mapping", "actions/x/action.yaml"),
            ("an expression this check does not accept",
             edit("v1.yml", "matrix.toolchain == 'stable' &&", "matrix.binding == 'stable' &&"),
             "is not one this check accepts", "v1.yml"),
            ("a second stable version", edit("v1-goldens.yml", literal, 'toolchain: "1.99.9"'),
             "versions in all", "v1-goldens.yml"),
            ("a second stable version in an expression", edit("v1.yml", f"&& '{pin}' ||", "&& '1.99.9' ||"),
             "stable role installs 1.99.9", "v1.yml"),
            ("a floating literal in a .yaml workflow",
             write(".github/workflows/planted.yaml", PLANTED.format(steps=f"      - uses: {dt}\n        with:\n          toolchain: nightly\n")),
             "is neither an exact X.Y.Z version", "workflows/planted.yaml"),
            ("the workflows folder gone", lambda d: shutil.rmtree(d / ".github" / "workflows"), "is not a folder", "workflows"),
            ("a repository whose files cannot be listed", write(".git", "gitdir: /nonexistent\n"),
             "the repository's files cannot be listed", "cannot be listed"),
            ("a nightly leg", edit("v1-abi.yml", "{binding: rust, toolchain: stable,", "{binding: rust, toolchain: nightly,"),
             "matrix leg 'nightly' reaches the install as it is", "v1-abi.yml"),
            ("a MAJOR.MINOR leg other than rust-version",
             edit("v1-abi.yml", "{binding: rust, toolchain: stable,", "{binding: rust, toolchain: '1.99',"),
             "matrix leg '1.99' reaches the install as it is", "v1-abi.yml"),
            ("a second version as a leg", edit("v1-abi.yml", "{binding: rust, toolchain: stable,", "{binding: rust, toolchain: 1.99.9,"),
             "versions in all", "v1-abi.yml"),
            ("an msrv leg under the stable-only expression",
             edit("v1.yml", r"(- binding: rust\n\s*toolchain: )stable\b", r"\1msrv", regex=True),
             "matrix leg 'msrv' is not mapped by this expression", "v1.yml"),
            ("a list-form matrix axis",
             edit("v1.yml", r"(?m)^([ ]*)matrix:\n([ ]*)include:", r"\1matrix:\n\2toolchain: [stable, nightly]\n\2include:", regex=True),
             "only an include list is read", "v1.yml"),
            ("a matrix that is an expression",
             write(".github/workflows/planted.yml", EXPRESSION_JOB.replace("matrix:\n{matrix}", "matrix: ${{{{ fromJSON(x) }}}}").format(
                 cond="matrix.binding == 'rust'", dt=dt, tc=t1, before="", after="")),
             "only an include list is read", "planted.yml"),
            ("a leg without a binding",
             edit("v1-abi.yml", "- {binding: rust, toolchain: stable,", "- {toolchain: nightly}\n          - {binding: rust, toolchain: stable,"),
             "has no binding string", "v1-abi.yml"),
            ("an include entry that is not a mapping",
             edit("v1-abi.yml", "- {binding: rust, toolchain: stable,", "- nightly\n          - {binding: rust, toolchain: stable,"),
             "]: is not a mapping", "v1-abi.yml"),
            ("an include that is not a list", expression_job("        include: ${{ fromJSON(x) }}"),
             "include is not a list", "planted.yml"),
            ("no Rust leg", expression_job("        include:\n          - {binding: go, toolchain: go1.27.x}"),
             "no Rust leg in the job's matrix", "planted.yml"),
            ("an msrv leg under the stable-only expression, in a planted job",
             expression_job("        include:\n          - {binding: rust, toolchain: msrv}"),
             "matrix leg 'msrv' is not mapped by this expression", "planted.yml"),
            ("no msrv step for the msrv expression", expression_job(rust_leg, tc=t2),
             "the msrv step is not", "planted.yml"),
            ("the msrv step after the install", expression_job(rust_leg, tc=t2, after=msrv_step),
             "the msrv step is not", "planted.yml"),
            ("an if that does not keep the step to Rust legs",
             edit("v1-abi.yml", r"if: matrix.binding == 'rust'(\n\s*uses: dtolnay)", r"if: matrix.os != 'x'\1", regex=True),
             "does not keep it to matrix.binding == 'rust'", "v1-abi.yml"),
            ("an if with ||",
             edit("v1-abi.yml", r"if: matrix.binding == 'rust'(\n\s*uses: dtolnay)",
                  r"if: true || matrix.os == 'x' && matrix.binding == 'rust'\1", regex=True),
             "does not keep it to matrix.binding == 'rust'", "v1-abi.yml"),
            ("the msrv step changed", edit("v1-abi.yml", 'echo "version=$v" >> "$GITHUB_OUTPUT"', 'echo "version=nightly" >> "$GITHUB_OUTPUT"'),
             "the msrv step is not", "v1-abi.yml"),
            ("rustup default in a run", steps("- run: rustup default nightly"), "run uses rustup", "planted.yml"),
            ("RUSTUP_TOOLCHAIN in a run", steps('- run: echo RUSTUP_TOOLCHAIN=nightly >> "$GITHUB_ENV"'),
             "run names RUSTUP_TOOLCHAIN", "planted.yml"),
            ("cargo +nightly in a run", steps("- run: cd rust && cargo +nightly build"),
             "run overrides the toolchain with +<toolchain>", "planted.yml"),
            ("a toolchain file written by a run", steps("- run: echo '[toolchain]' > rust-toolchain.toml"),
             "run names a toolchain file", "planted.yml"),
            ("RUSTUP_TOOLCHAIN in an env",
             write(".github/workflows/planted.yml", "on: push\nenv:\n  RUSTUP_TOOLCHAIN: nightly\njobs: {}\n"),
             "sets RUSTUP_TOOLCHAIN in a mapping", "planted.yml"),
            ("a run that is not a string", steps("- run: [a]"), "run is not a string", "planted.yml"),
            ("a toolchain file in the tree", write("rust/rust-toolchain.toml", '[toolchain]\nchannel = "nightly"\n'),
             "a toolchain file overrides every install", "rust/rust-toolchain.toml"),
            ("cargo-audit unpinned", edit("ci.yml", audit_line, "cargo install cargo-audit --locked"),
             "mentions cargo-audit but is not exactly", "ci.yml"),
            ("the cargo-audit pin in a comment", edit("ci.yml", audit_line, 'cargo install cargo-audit --locked  # --version "=0.23.0"'),
             "mentions cargo-audit but is not exactly", "ci.yml"),
            ("the cargo-audit install continued onto a second line",
             edit("ci.yml", audit_line, audit_line + " \\\n            --git https://example.invalid/x"),
             "continues, or is continued from, another line", "ci.yml"),
            ("the cargo-audit install continued from the line before",
             edit("ci.yml", audit_line, "cargo install --git https://example.invalid/x \\\n          " + audit_line),
             "continues, or is continued from, another line", "ci.yml"),
            ("cargo-audit handed to an action", steps("- uses: taiki-e/install-action@0000000000000000000000000000000000000000",
                                                      "  with:", "    tool: cargo-audit"),
             "hands cargo-audit to an action", "planted.yml"),
            ("no cargo-audit install", edit("ci.yml", audit_line + "\n", ""), "no cargo-audit install found", "workflows"),
            ("two cargo-audit versions", steps('- run: cargo install cargo-audit --locked --version "=0.22.0"'),
             "cargo-audit installs at", "workflows"),
            ("no dtolnay/rust-toolchain step", only(PLANTED.format(steps=f"      - run: {audit_line}\n")),
             "no dtolnay/rust-toolchain step found", "workflows"),
            ("no exact version for the stable role",
             only(PLANTED.format(steps=f'      - uses: {dt}\n        with:\n          toolchain: "{minimum}"\n      - run: {audit_line}\n')),
             "no exact version is installed for the stable role", "workflows"),
            ("rust/Cargo.toml without rust-version",
             lambda d: (d / "rust" / "Cargo.toml").write_text(
                 re.sub(r"(?m)^rust-version\s*=.*\n", "", (d / "rust" / "Cargo.toml").read_text(encoding="utf-8")), encoding="utf-8"),
             "no rust-version line", "rust/Cargo.toml"),
            ("a key twice", edit("v1-goldens.yml", literal, f"{literal}\n          toolchain: nightly"), "appears twice", "v1-goldens.yml"),
            ("a file that is not YAML", write(".github/workflows/planted.yml", "on: push\njobs: [\n"), "is not YAML this check reads", "planted.yml"),
            ("a workflow that is not a mapping", write(".github/workflows/planted.yml", "- a\n"), "the document is not a mapping", "planted.yml"),
            ("jobs that are not a mapping", write(".github/workflows/planted.yml", "on: push\njobs: [a]\n"), "jobs is not a mapping", "planted.yml"),
            ("a job that is not a mapping", write(".github/workflows/planted.yml", "on: push\njobs:\n  a: b\n"), "the job is not a mapping", "planted.yml"),
            ("steps that are not a list", write(".github/workflows/planted.yml", "on: push\njobs:\n  a:\n    steps: b\n"),
             "steps is not a list", "planted.yml"),
            ("a step that is not a mapping", steps("- b"), "a step that is not a mapping", "planted.yml"),
        ]
        bad = 0
        for name, plant, needle, where in plants:
            copy = work / "plant"
            if copy.exists():
                shutil.rmtree(copy)
            shutil.copytree(base, copy)
            plant(copy)
            errors, _ = check(copy / ".github" / "workflows", copy)
            hit = [e for e in errors if needle in e and where in e]
            if hit:
                print(f"selftest: caught {name!r}: {hit[0][:200]}")
            else:
                print(f"selftest FAIL: {name!r} was not refused with {needle!r} naming {where}: {errors}")
                bad += 1

        # A toolchain file is found through git in a work tree too, untracked
        # but not ignored; an ignored one is not in a checkout, so not listed.
        repo = work / "repo"
        shutil.copytree(base, repo)
        (repo / "rust-toolchain").write_text("1.99.9\n", encoding="utf-8")
        (repo / "ignored").mkdir()
        (repo / "ignored" / "rust-toolchain").write_text("1.99.9\n", encoding="utf-8")
        (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
        init = subprocess.run(["git", "init", "-q", str(repo)], capture_output=True)
        found = toolchain_files(repo) if init.returncode == 0 else []
        if found == ["rust-toolchain"] and (repo / ".git").is_dir():
            print("selftest: caught 'a toolchain file in a git work tree': rust-toolchain")
        else:
            print(f"selftest FAIL: a toolchain file in a git work tree was not found through git: {found} {init.stderr!r}")
            bad += 1

        for what, accepted in [
            (f"a literal equal to rust-version {minimum}", edit("release-rust.yml", literal, f'toolchain: "{minimum}"')),
            ("a local composite action named for Rust, pinned",
             lambda d: (write(".github/actions/setup-rust/action.yml", composite.format(dt=dt, tc=f'"{pin}"'))(d),
                        steps("- uses: ./.github/actions/setup-rust")(d))),
        ]:
            copy = work / "plant"
            shutil.rmtree(copy)
            shutil.copytree(base, copy)
            accepted(copy)
            errors, _ = check(copy / ".github" / "workflows", copy)
            if errors:
                print(f"selftest FAIL: {what} was refused: {errors}")
                bad += 1
        if bad:
            return 1
        print(f"selftest: all {len(plants) + 1} planted faults were refused with their own messages, "
              "a rust-version literal and a pinned local composite action are accepted, and the unplanted copy passes")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--selftest", action="store_true", help="plant faults in a copy and require each to fail")
    ap.add_argument("--dir", default=str(ROOT / ".github" / "workflows"), help="the workflows folder")
    ap.add_argument("--root", default=str(ROOT), help="the repository: rust/Cargo.toml and toolchain files")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    errors, stable = check(args.dir, Path(args.root))
    for e in errors:
        print(f"FAIL {e}")
    if errors:
        print(f"check-rust-toolchain-pin: {len(errors)} violation(s)")
        return 1
    print(
        f"check-rust-toolchain-pin: ok; stable role installs {stable[0]}, minimum is rust-version "
        f"{msrv(Path(args.root))}, no toolchain file, cargo-audit pinned"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
