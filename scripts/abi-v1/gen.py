#!/usr/bin/env python3
"""gen.py: generate the chtypes ABI v1 layer from its description.

    scripts/abi-v1/gen.py --write         regenerate every output from spec/abi-v1/
    scripts/abi-v1/gen.py --check         fail if any output differs from what --write would write
    scripts/abi-v1/gen.py --fingerprint   print CHS_ABI_FINGERPRINT
    scripts/abi-v1/gen.py --extract-v0    rewrite spec/abi-v1/v0-symbols.json from the released tags
    scripts/abi-v1/gen.py --selftest      prove every refusal fires, on temporary copies of the tree

    scripts/abi-v1/gen.py --major 2 --write|--check|--fingerprint
                                          the same, for ABI v2 (UNSTABLE): spec/abi-v2/ and its own outputs

MAJORS. Without --major, everything here is ABI v1 and behaves exactly as it
did before ABI v2 existed: the same inputs, outputs, banners and messages.
`--major N` reads spec/abi-vN/ instead and runs only the emitters that
generate for N (emit/__init__.py, MAJORS), into N's own paths: for ABI v2,
include/v2/chtypes.h, spec/abi-v2/generated/exports.txt and the block of
docs/reference/abi-v2.md. Each major's banner names its own command and
description, so one major's stale-file scan never sees, flags or deletes
another's outputs. From generation 2 on, the description is also held to its
generation's rules (model.py, generation_rule_problems). The generator keeps
its path under scripts/abi-v1/ because ABI v1's banner, which every v1 output
carries, names that path: moving it would change every v1 output. --selftest
proves both majors whatever --major says, so it refuses --major.

WHAT IT DOES. spec/abi-v1/abi.json is the ABI: types, enums, constants,
functions, the build_info shape, the document vocabularies. The SDK owns it
(decision D1.5) and its fingerprint, `sha256:` + the sha256 of its RFC 8785
canonical form (D1.1, scripts/abi-v1/jcs.py), is the ABI's identity. Every
other file that states the ABI is GENERATED from it by the emitters under
scripts/abi-v1/emit/, one module per output family, discovered by file name:
the C header include/chtypes.h, the export list, the generated block of
docs/reference/abi-v1.md, and each binding's declaration layer, stub and
conformance cases as those emitters land. Python 3.11+, standard library only.

WHAT --check REFUSES, each named with the file and, for a drifted output, the
first differing line:

  * an output that differs from the generator's, or is missing;
  * a file carrying the generated banner that no emitter produces any more
    (stale; --write deletes it);
  * a description outside the canonicalizable subset (non-ASCII, a float, an
    integer at or beyond 2**53, a duplicate key) or failing its JSON Schema;
  * a cross-reference the schema cannot express (model.py's third layer):
    among them a FIRM function that names a provisional handle or enum, a
    docs.md section missing for a symbol or present for none, a v0 name
    reused with a different signature while sdk.json's reuse_v0_names is
    false (D1.3), and ANY reused v0 name without the chs_abi_revision
    tombstone;
  * a generated file under a binding's source tree that matches the security
    carve-out's verification needles, read from scripts/policy-merge-check.py
    itself (its binding_of and verification_hits), so a generated file can
    never silently become verification code that no carve-out entry covers.

--selftest proves each of those fires, by planting it in a temporary copy of
the inputs and running --check there, and proves --write is deterministic
(two runs, identical bytes) and leaves hand-written text outside a generated
block alone. It then does the same for ABI v2 beside ABI v1 in one copy:
neither major's --write or --check touches the other's outputs, and each
generation-2 rule refuses a planted violation. It never touches the real tree.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))

import emit  # noqa: E402
import conditions as conds  # noqa: E402
import jcs  # noqa: E402
import majors as bmajors  # noqa: E402
import model as abimodel  # noqa: E402
from emit.header import ProseError  # noqa: E402

PMC = "scripts/policy-merge-check.py"
# Directories never walked for stale generated files: build and dependency
# output, VCS metadata, other worktrees.
SKIP_DIRS = frozenset(
    {".git", "node_modules", "target", ".venv", "dist", "build", ".worktrees", ".claude", "__pycache__", ".bin"}
)


# ------------------------------------------------------------------- outputs


def command(major: int) -> str:
    """How to run this generator for one major, as its messages print it."""
    return "scripts/abi-v1/gen.py" if major == 1 else f"scripts/abi-v1/gen.py --major {major}"


def binding_majors(root: Path) -> bmajors.Majors:
    """spec/binding-majors.json at `root` (scripts/abi-v1/majors.py): which
    major each binding's emitter runs for."""
    try:
        return bmajors.load(root)
    except bmajors.MajorsError as e:
        raise abimodel.ModelError(str(e).split("\n")) from None


def discover(root: Path, major: int) -> list:
    try:
        return emit.discover(major, binding_majors(root))
    except emit.MajorsMismatch as e:
        raise abimodel.ModelError([str(e)]) from None


def build(root: Path, major: int = 1) -> tuple[abimodel.Model, list[emit.Output]]:
    model = abimodel.load(root, major)
    outs: list[emit.Output] = []
    seen: dict[str, str] = {}
    for mod in discover(root, major):
        for o in mod.outputs(model):
            key = f"{o.path}#{o.block}" if o.block else o.path
            if key in seen:
                raise abimodel.ModelError([f"{o.path}: produced by both {seen[key]} and {mod.__name__}"])
            seen[key] = mod.__name__
            outs.append(o)
    return model, outs


def splice(path: str, existing: str, name: str, body: str) -> str:
    begin, end = emit.block_markers(name)
    lines = existing.split("\n")
    b = [i for i, line in enumerate(lines) if line.strip() == begin]
    e = [i for i, line in enumerate(lines) if line.strip() == end]
    if len(b) != 1 or len(e) != 1 or b[0] >= e[0]:
        raise abimodel.ModelError(
            [
                f"{path}: needs exactly one {begin!r} line followed by exactly one {end!r} line (found {len(b)} and {len(e)})"
            ]
        )
    # A blank line before the end marker: Markdown formatters (dprint) require
    # one between a paragraph and an HTML comment.
    return "\n".join(lines[: b[0] + 1] + body.rstrip("\n").split("\n") + [""] + lines[e[0] :])


def expected_files(root: Path, outs: list[emit.Output], major: int = 1) -> dict[str, str]:
    """path -> the complete text the tree should hold."""
    banner_re = emit.banner_re(major)
    want: dict[str, str] = {}
    for o in outs:
        if o.content is not None:
            if not banner_re.search(o.content[:512]):
                raise abimodel.ModelError([f"{o.path}: the emitter's output has no banner in its first 512 bytes"])
            want[o.path] = o.content
            continue
        base = want.get(o.path)
        if base is None:
            try:
                base = (root / o.path).read_text(encoding="utf-8")
            except OSError:
                raise abimodel.ModelError(
                    [f"{o.path}: the generated block {o.block!r} needs this hand-written file to exist"]
                ) from None
        want[o.path] = splice(o.path, base, o.block, f"{o.body}")
    return want


def produced_outputs(root: Path = ROOT, major: int = 1) -> frozenset[str]:
    """The paths one major's emitters produce whole (the files that carry a banner), as repository-relative POSIX paths; ABI v1's by default.

    The three source checks that exempt generated files (check-no-hand-decls.py, check-no-error-code-table.py, check-quoting-passthrough.py) exempt a file only if it is in this set AND carries the banner. Membership, not the banner alone, because the stale-banner scan in check() skips SKIP_DIRS, so a hand-written file with a copied banner under such a directory would pass both. The set comes from the repository this script lives in, so a check run over a planted tree still names real output paths.
    """
    _, outs = build(root, major)
    return frozenset(o.path for o in outs if o.content is not None)


def produced_by_major(root: Path = ROOT) -> dict[int, frozenset[str]]:
    """produced_outputs() for every major the generator knows: what the
    source checks exempt, per major."""
    return {m: produced_outputs(root, m) for m in abimodel.MAJORS}


def is_generated(rel: str, text: str, produced: dict[int, frozenset[str]]) -> bool:
    """Whether `rel` is a generated file: a path some major's emitters produce
    AND, in its first 512 bytes, THAT major's real banner. A file another
    major produces, or carrying another major's banner, is not exempt."""
    head = text[:512]
    return any(rel in paths and emit.banner_re(m).search(head) for m, paths in produced.items())


def banner_files(root: Path, major: int = 1) -> list[str]:
    """Every file whose first 512 bytes carry a real generated banner of this
    major's (another major's banner never matches: emit.banner_prefix)."""
    banner_re = emit.banner_re(major)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                with open(path, "rb") as f:
                    head = f.read(512)
            except OSError:
                continue
            if banner_re.search(head.decode("utf-8", "replace")):
                found.append(path.relative_to(root).as_posix())
    return found


def load_carve_out(root: Path):
    """scripts/policy-merge-check.py, imported for its binding_of and
    verification_hits: the same derivation the required check runs."""
    path = root / PMC
    spec = importlib.util.spec_from_file_location("_abi_v1_policy_merge_check", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise abimodel.ModelError([f"{PMC}: cannot load it, and the verification-needle check needs it"])
    mod = importlib.util.module_from_spec(spec)
    # Registered before it runs: its dataclasses resolve their module through
    # sys.modules while the class bodies execute.
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        del sys.modules[spec.name]
        raise
    return mod


def needle_problems(root: Path, want: dict[str, str]) -> list[str]:
    pmc = load_carve_out(root)
    out = []
    for path, text in sorted(want.items()):
        g = pmc.binding_of(path)
        if g is None:
            continue
        hits = pmc.verification_hits(g.binding, text)
        if hits:
            out.append(
                f"{path}: a generated {g.binding} file matches the verification needle {hits[0]!r} "
                f"({PMC}); generated code must never be verification code (spell a digest `sha256:<hex>`)"
            )
    return out


def first_difference(want: str, have: str) -> str:
    a, b = want.split("\n"), have.split("\n")
    for i, (x, y) in enumerate(zip(a, b, strict=False), 1):
        if x != y:
            return f"line {i}: expected {x[:120]!r}, found {y[:120]!r}"
    i = min(len(a), len(b)) + 1
    return f"line {i}: " + ("the tree's copy ends early" if len(a) > len(b) else "the tree's copy has extra lines")


def check(root: Path, major: int = 1) -> list[str]:
    try:
        model, outs = build(root, major)
        want = expected_files(root, outs, major)
    except abimodel.ModelError as e:
        return e.problems
    except ProseError as e:
        return [str(e)]
    problems = []
    # A build-time file is never committed, so nothing else would notice that it
    # no longer renders: a stub's canned document without a member that is now
    # required, for one.
    for mod in discover(root, major):
        fn = getattr(mod, "render_files", None)
        if callable(fn):
            try:
                fn(model)
            except ValueError as e:
                problems.append(f"emit/{mod.__name__.rsplit('.', 1)[-1]}.py renders no build-time file: {e}")
    for path, text in sorted(want.items()):
        try:
            have = (root / path).read_text(encoding="utf-8")
        except OSError:
            problems.append(f"{path}: missing; run {command(major)} --write")
            continue
        if have != text:
            problems.append(
                f"{path}: differs from the generator's output ({first_difference(text, have)}); "
                f"edit {abimodel.spec(major).dir}/ and run {command(major)} --write, never the output"
            )
    produced = set(want)
    for path in banner_files(root, major):
        if path not in produced:
            problems.append(
                f"{path}: stale; it carries the generated banner but no emitter produces it (--write deletes it)"
            )
    try:
        problems += needle_problems(root, want)
    except abimodel.ModelError as e:
        problems += e.problems
    return problems + unread_prose(root, model)


def prose_sentences(model: abimodel.Model) -> dict[str, tuple[str, str, dict]]:
    """Every sentence of docs.md that says something about a document's member."""
    schemas = {n: d.schema for n, d in model.documents.items() if d.schema is not None}
    prose = {"Preamble": model.docs.preamble, "Rules": model.docs.rules, **model.docs.sections}
    inputs = {n: d.schema for n, d in model.inputs.items()}
    return conds.sentences(schemas, inputs, model.conditions, prose)


def _start(section: str, sentence: str) -> str:
    return f"{section}: {textwrap.shorten(sentence, 80, placeholder='')}"


def unread_prose(root: Path, model: abimodel.Model) -> list[str]:
    """The sentences nobody has compared with the tables (conditions.py)."""
    if model.conditions is None:
        return []
    path = model.spec.presence_read_json
    try:
        read = json.loads((root / path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"{path}: unreadable ({e})"]
    now = prose_sentences(model)
    out = [
        f"{path}: a sentence about {', '.join(f'`{m}`' for m in about) or 'presence'} is new, or it or the tables "
        f"changed; compare it with them (gen.py --major {model.major} --read-prose): {_start(section, sentence)}"
        for digest, (section, sentence, about) in now.items()
        if read.get(digest) != _start(section, sentence)
    ]
    return out + [f"{path}: {d} is no sentence of {model.spec.docs_md} any more: {read[d]}" for d in read if d not in now]


def read_prose(root: Path, major: int) -> None:
    """Print each unread sentence with what the tables say, and record it."""
    model = abimodel.load(root, major)
    path = root / model.spec.presence_read_json
    read = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    now = prose_sentences(model)
    for digest, (section, sentence, about) in now.items():
        if digest not in read:
            print(f"[{section}] {sentence}")
            for member, says in about.items():
                for fact, places in says.items():
                    print(f"    `{member}` {fact} ({', '.join(places)})")
    text = json.dumps({d: _start(sec, sen) for d, (sec, sen, _) in now.items()}, indent=2, ensure_ascii=False)
    path.write_text(text + "\n", encoding="utf-8")


def write(root: Path, major: int = 1) -> list[str]:
    _, outs = build(root, major)
    want = expected_files(root, outs, major)
    for path, text in want.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_text(encoding="utf-8") != text:
            target.write_text(text, encoding="utf-8")
    removed = []
    for path in banner_files(root, major):
        if path not in want:
            (root / path).unlink()
            removed.append(path)
    return removed


def render(root: Path, emitter: str, out: Path, major: int = 1) -> list[str]:
    """Write one emitter's build-time files under `out`; return their paths."""
    if not re.fullmatch(r"[a-z][a-z0-9_]*", emitter):
        raise ValueError(f"{emitter!r} is not an emitter module name")
    model = abimodel.load(root, major)
    mod = {m.__name__.rsplit(".", 1)[-1]: m for m in discover(root, major)}.get(emitter)
    if mod is None:
        if major != 1 and (HERE / "emit" / f"{emitter}.py").is_file():
            raise ValueError(f"emit/{emitter}.py does not generate for ABI v{major} (its MAJORS)")
        raise ValueError(f"no emitter scripts/abi-v1/emit/{emitter}.py")
    fn = getattr(mod, "render_files", None)
    if not callable(fn):
        raise ValueError(f"emit/{emitter}.py defines no render_files(model)")
    written = []
    base = out.resolve()
    for rel, text in sorted(fn(model).items()):
        target = (base / rel).resolve()
        if base not in target.parents:
            raise ValueError(f"emit/{emitter}.py: {rel!r} escapes the output directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        written.append(str(target))
    return written


# ---------------------------------------------------------------- v0 symbols


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def _version_key(tag: str) -> tuple:
    binding, _, version = tag.partition("/v")
    return tuple(int(p) for p in version.split(".")), binding


def parse_prototypes(text: str, where: str) -> dict[str, tuple[str, list[str]]]:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"//[^\n]*", " ", text)
    text = re.sub(r"^\s*#.*$", "", text, flags=re.M)
    protos: dict[str, tuple[str, list[str]]] = {}
    for m in re.finditer(r"CHS_API\s+([^;{}]+?)\b(chs_\w+)\s*\(([^;{}]*?)\)\s*;", text, flags=re.S):
        ret, name, params = m.group(1), m.group(2), m.group(3)
        if "(" in params or "..." in params:
            raise SystemExit(f"{where}: {name}: a function-pointer or variadic parameter; refusing to guess")
        plist = [p.strip() for p in params.split(",") if p.strip()]
        types = []
        if plist != ["void"]:
            for p in plist:
                d = abimodel.norm_c(p)
                mm = re.match(r"^(.*?)\s*\b([A-Za-z_]\w*)$", d)
                types.append(abimodel.norm_c(mm.group(1)) if mm and mm.group(1) else d)
        if name in protos:
            raise SystemExit(f"{where}: {name} declared twice")
        protos[name] = (abimodel.norm_c(ret), types)
    if not protos:
        raise SystemExit(f"{where}: no CHS_API prototypes")
    return protos


def _dump(obj, indent: int = 0) -> str:
    """JSON with objects indented and arrays of scalars kept on one line."""
    pad = "  " * indent
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        items = [f"{pad}  {json.dumps(k)}: {_dump(v, indent + 1)}" for k, v in obj.items()]
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"
    if isinstance(obj, list) and any(isinstance(x, (dict, list)) for x in obj):
        items = [f"{pad}  {_dump(v, indent + 1)}" for v in obj]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    return json.dumps(obj)


def extract_v0(root: Path, major: int = 1) -> None:
    tags = sorted((t for t in _git(root, "tag", "-l", "*/v0.*").split() if t), key=_version_key)
    if not tags:
        raise SystemExit("--extract-v0: no */v0.* tags; fetch them (git fetch --tags)")
    sigs: dict[str, dict[tuple, list[str]]] = {}
    for tag in tags:
        text = _git(root, "show", f"{tag}:include/chtypes.h")
        for name, (ret, params) in parse_prototypes(text, f"{tag}:include/chtypes.h").items():
            sigs.setdefault(name, {}).setdefault((ret, tuple(params)), []).append(tag)
    doc = {
        "_note": "Every chs_* prototype in include/chtypes.h at every released tag (the four bindings, v0.x), "
        "extracted by scripts/abi-v1/gen.py --extract-v0. Types are normalized; parameter names are dropped. "
        "The D1.3 check compares each described function against every v0 signature of its name.",
        "tags": tags,
        "symbols": {
            name: [{"returns": r, "params": list(p), "tags": ts} for (r, p), ts in sorted(by.items())]
            for name, by in sorted(sigs.items())
        },
    }
    text = _dump(doc) + "\n"
    jcs.loads(text)  # the model reads it strictly: prove it can
    v0_json = abimodel.spec(major).v0_json
    (root / v0_json).write_text(text, encoding="utf-8")
    print(f"--extract-v0: {len(sigs)} symbols across {len(tags)} tags -> {v0_json}")


# ------------------------------------------------------------------ selftest


JCS_VECTORS = [
    ('{"b":1,"a":2}', '{"a":2,"b":1}'),
    (' { "a" : [ 1 , 2 ] , "c" : { } , "d" : [ ] } ', '{"a":[1,2],"c":{},"d":[]}'),
    ('{"z":[3,1,{"y":null,"x":true}],"a":false}', '{"a":false,"z":[3,1,{"x":true,"y":null}]}'),
    ('{"b":0,"B":0,"_":0,"1":0,"a_b":0,"ab":0}', '{"1":0,"B":0,"_":0,"a_b":0,"ab":0,"b":0}'),
    ("[0,-0,9007199254740991,-9007199254740991,-1]", "[0,0,9007199254740991,-9007199254740991,-1]"),
    ('{"s":"\\u0000\\u001f\\b\\f\\n\\r\\t\\"\\\\\\/\\u007f~ "}', '{"s":"\\u0000\\u001f\\b\\f\\n\\r\\t\\"\\\\/\x7f~ "}'),
    ('{"e":"\\u0041\\u000B"}', '{"e":"A\\u000b"}'),
]
JCS_REFUSALS = [
    ("1.0", "floating-point"),
    ("[1e2]", "floating-point"),
    ('{"a":NaN}', "constant"),
    ("[Infinity]", "constant"),
    ('{"\\u00e9":1}', "non-ASCII key"),
    ('["\\u00e9"]', "non-ASCII string"),
    ('{"a":1,"a":2}', "duplicate object key"),
    ("9007199254740992", "outside"),
    ("-9007199254740992", "outside"),
    (b"\xff", "not UTF-8"),
]


def _selftest_jcs() -> list[str]:
    fails = []
    for text, want in JCS_VECTORS:
        got = jcs.canonicalize(jcs.loads(text)).decode("utf-8")
        if got != want:
            fails.append(f"jcs: {text!r} canonicalized to {got!r}, RFC 8785 says {want!r}")
    for text, why in JCS_REFUSALS:
        try:
            jcs.loads(text)
            fails.append(f"jcs: {text!r} was accepted; it must refuse ({why})")
        except jcs.JCSError as e:
            if why not in str(e):
                fails.append(f"jcs: {text!r} refused for {e}, expected {why!r}")
    want = "sha256:" + hashlib.sha256(b'{"a":1}').hexdigest()
    if jcs.fingerprint(b'{ "a" : 1 }') != want:
        fails.append("jcs: the fingerprint is not sha256 over the canonical bytes")
    return fails


def _selftest_validator() -> list[str]:
    v = abimodel.validate
    cases = [
        ({"a": 1}, {"type": "object", "required": ["a", "b"]}, "missing required 'b'"),
        ({"a": 1}, {"type": "object", "additionalProperties": False}, "not allowed"),
        (True, {"const": 1}, "must be 1"),
        (1, {"enum": [True]}, "is not one of"),
        ("x1", {"pattern": "^[a-z]+$"}, "does not match"),
        ([1, 1], {"uniqueItems": True}, "duplicate item"),
        ({"k": "s"}, {"oneOf": [{"type": "object"}, {"required": ["k"]}]}, "matches 2 oneOf"),
        ({"K": 1}, {"propertyNames": {"pattern": "^[a-z]+$"}}, "does not match"),
        (5, {"$ref": "#/$defs/s", "$defs": {"s": {"type": "string"}}}, "expected string"),
    ]
    fails = []
    for inst, sch, frag in cases:
        errs = v(inst, sch)
        if not any(frag in e for e in errs):
            fails.append(f"validate: {inst!r} against {sch!r} gave {errs!r}, expected one naming {frag!r}")
    if v({"a": [1, "x"]}, {"properties": {"a": {"type": "array"}}}):
        fails.append("validate: a valid instance was refused")
    if not abimodel.schema_keyword_problems({"if": {}}):
        fails.append("validate: an unimplemented keyword (`if`) was not refused")
    return fails


def _selftest_build_info(model: abimodel.Model) -> list[str]:
    """The description's build_info schema accepts the example the artifact
    producer published for chs_build_info() (an unknown extra field
    included, since a new field must not be a refusal) and refuses each
    malformation a loader must refuse."""
    good = {
        "schema": 1,
        "abi": 1,
        "abi_fingerprint": "sha256:" + "4b" * 32,
        "clickhouse_version": "26.8.15.10",
        "channel": "lts",
        "clickhouse_minor": "26.8",
        "clickhouse_commit": "a" * 40,
        "core_commit": "b" * 40,
        "build": "20261001.183455",
        "inputs_sha256": "c" * 64,
        "os": "linux",
        "arch": "arm64",
        "toolchain": {"cc": "clang 21"},
        "capabilities": {
            "input_formats": ["JSONEachRow", "CSV"],
            "export_formats": ["JSONCompactEachRow"],
            "doc_flags": ["values", "transforms", "defaults"],
            "features": ["default_generators"],
        },
        "a_later_field": "accepted",
    }
    fails = []
    errs = abimodel.validate(good, model.build_info_schema)
    if errs:
        fails.append(f"build_info: the published example was refused: {errs}")
    bad = {
        "a missing field": lambda d: d.pop("build"),
        "schema 2": lambda d: d.update(schema=2),
        "a build spelled as a date": lambda d: d.update(build="2026-10-01"),
        "an uppercase fingerprint": lambda d: d.update(abi_fingerprint="sha256:" + "4B" * 32),
        "a fingerprint without its prefix": lambda d: d.update(abi_fingerprint="4b" * 32),
        "abi as a string": lambda d: d.update(abi="1"),
        "capabilities without doc_flags": lambda d: d["capabilities"].pop("doc_flags"),
        "capabilities without features": lambda d: d["capabilities"].pop("features"),
        "a feature that is not a string": lambda d: d["capabilities"].update(features=[1]),
    }
    for what, mutate in bad.items():
        d = json.loads(json.dumps(good))
        mutate(d)
        if not abimodel.validate(d, model.build_info_schema):
            fails.append(f"build_info: {what} was accepted")
    return fails


def _selftest_byte_strings(model: abimodel.Model) -> list[str]:
    """The byte_strings rule as the description's own document schemas
    enforce it: one form or the other, never both, a name always present,
    base64 only in its standard alphabet."""
    good = {
        "outcome": "accepted",
        "input_span": {"off": 0, "len": 6},
        "unknown_fields": [{"name": "u"}, {"name_b64": "/w=="}],
        "cols": [
            {"name": "s", "null": False, "stored_b64": "/wCA", "input_b64": "/wCA", "value_b64": "/wCA"},
            {"name_b64": "/2s=", "null": False, "stored": "x", "value_b64": "eA=="},
        ],
        "err_b64": "/w==",
    }
    schema = model.documents["row"].schema
    fails = []
    errs = abimodel.validate(good, schema)
    if errs:
        fails.append(f"byte_strings: a well-formed row document was refused: {errs}")
    bad = {
        "a rendering in both forms": lambda d: d["cols"][0].update(stored="x"),
        "a message in both forms": lambda d: d.update(err="boom"),
        "a column with no name in either form": lambda d: d["cols"][0].pop("name"),
        "a column name in both forms": lambda d: d["cols"][1].update(name="k"),
        "an unknown field as a bare string": lambda d: d["unknown_fields"].append("raw"),
        "base64 outside the standard alphabet": lambda d: d["cols"][0].update(stored_b64="_-8"),
        "unpadded base64": lambda d: d["cols"][0].update(value_b64="/wC"),
    }
    for what, mutate in bad.items():
        d = json.loads(json.dumps(good))
        mutate(d)
        if not abimodel.validate(d, schema):
            fails.append(f"byte_strings: {what} was accepted")
    batch = model.documents["batch"].schema
    gb = {
        "rows": [good],
        "unconsumed": [],
        "framing": {"bom_skipped": None, "container": None, "header": {"consumed": True, "lines": 1, "names": [{"name_b64": "/w=="}]}},
        "engine_rows": [[{"name": "s", "null": False, "stored_b64": "/wCA", "value_b64": "/wCA"}]],
    }
    errs = abimodel.validate(gb, batch)
    if errs:
        fails.append(f"byte_strings: a well-formed batch document was refused: {errs}")
    gb["engine_rows"] = [{"s": "x"}]
    if not abimodel.validate(gb, batch):
        fails.append("byte_strings: an engine row keyed by column name (rev-6's shape) was accepted")
    return fails


def _copy_inputs(src: Path, dst: Path, outs: list[emit.Output], extra: tuple[str, ...] = ()) -> None:
    paths = {"spec/abi-v1", "scripts/abi-v1", PMC, bmajors.MAP, *extra} | {o.path for o in outs}
    for rel in sorted(paths):
        s, d = src / rel, dst / rel
        if s.is_dir():
            shutil.copytree(s, d, ignore=shutil.ignore_patterns("__pycache__"))
        elif s.is_file():
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)


def _run(root: Path, *args: str) -> tuple[int, str]:
    p = subprocess.run(
        [sys.executable, str(root / "scripts/abi-v1/gen.py"), *args],
        cwd=root,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return p.returncode, p.stdout + p.stderr


def _edit(path: Path, old: str, new: str, count: int = 1) -> None:
    text = path.read_text(encoding="utf-8")
    if old not in text:
        raise AssertionError(f"selftest plant: {old!r} not found in {path}")
    path.write_text(text.replace(old, new, count), encoding="utf-8")


def _json_edit(path: Path, fn) -> None:
    """Mutate a JSON file through its parsed form, so a plant never depends
    on how the file happens to be formatted."""
    data = json.loads(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _fn_entry(data: dict, name: str) -> dict:
    for f in data["functions"]:
        if f["name"] == name:
            return f
    raise AssertionError(f"selftest plant: no function {name!r}")


def _drop_section(path: Path, name: str) -> None:
    text = path.read_text(encoding="utf-8")
    pat = re.compile(r"^### `?" + re.escape(name) + r"`?\n.*?(?=^#{2,3} )", re.S | re.M)
    if not pat.search(text):
        raise AssertionError(f"selftest plant: no section {name!r} in {path}")
    path.write_text(pat.sub("", text, count=1), encoding="utf-8")


def _tree_digest(root: Path, paths: list[str]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(p.encode() + b"\0" + (root / p).read_bytes() + b"\0")
    return h.hexdigest()


def _selftest_tree() -> list[str]:
    fails: list[str] = []
    _, outs = build(ROOT)
    with tempfile.TemporaryDirectory(prefix="abi-v1-selftest-") as tmp:
        pristine = Path(tmp) / "pristine"
        _copy_inputs(ROOT, pristine, outs)

        # --write is deterministic, and --check accepts what it wrote.
        rc, log = _run(pristine, "--write")
        if rc:
            return [f"--write failed on a copy of the tree:\n{log}"]
        paths = sorted({o.path for o in outs})
        first = _tree_digest(pristine, paths)
        rc, log = _run(pristine, "--write")
        if rc or _tree_digest(pristine, paths) != first:
            fails.append("--write run twice did not produce byte-identical outputs")
        rc, log = _run(pristine, "--check")
        if rc:
            return fails + [f"--check refused what --write had just written:\n{log}"]

        n = 0

        def plant(what: str, mutate, expect: str | None, args: tuple[str, ...] = ("--check",)) -> None:
            nonlocal n
            n += 1
            work = Path(tmp) / f"plant-{n}"
            shutil.copytree(pristine, work)
            try:
                mutate(work)
            except AssertionError as e:
                fails.append(f"plant {n} ({what}): could not be planted: {e}")
                return
            rc, log = (0, "")
            for a in args:
                rc, log = _run(work, a)
            if expect is None:
                if rc != 0:
                    fails.append(f"plant {n} ({what}): expected --check to pass, it failed:\n{log}")
            elif rc == 0:
                fails.append(f"plant {n} ({what}): --check passed; it must refuse")
            elif expect not in log:
                fails.append(f"plant {n} ({what}): refused, but not for {expect!r}:\n{log}")

        abi, sdk, docs = "spec/abi-v1/abi.json", "spec/abi-v1/sdk.json", "spec/abi-v1/docs.md"

        # A hand edit to any generated file is drift.
        for o in outs:
            if o.content is not None:
                plant(f"hand edit to {o.path}", lambda w, p=o.path: _edit(w / p, "\n", "\n/* hand */\n"), o.path)
            else:
                begin, _ = emit.block_markers(o.block)
                plant(
                    f"hand edit inside the block of {o.path}",
                    lambda w, p=o.path, b=begin: _edit(w / p, b + "\n", b + "\nhand-written\n"),
                    o.path,
                )
                plant(
                    f"hand edit outside the block of {o.path} is allowed",
                    lambda w, p=o.path, b=begin: _edit(w / p, b, "Hand-written prose stays.\n\n" + b),
                    None,
                )
                plant(
                    f"a missing end marker in {o.path}",
                    lambda w, p=o.path, blk=o.block: _edit(w / p, emit.block_markers(blk)[1], ""),
                    "exactly one",
                )

        plant("a schema violation", lambda w: _json_edit(w / abi, lambda d: d.update(surprise=1)), "abi.schema.json")
        plant(
            "a float in the description", lambda w: _json_edit(w / abi, lambda d: d.update(abi=1.0)), "floating-point"
        )
        plant(
            "a non-ASCII string in the description",
            lambda w: _json_edit(w / abi, lambda d: d["library"].update(stem="libchtyp\u00e9s")),
            "non-ASCII",
        )
        plant("a duplicate key", lambda w: _edit(w / abi, "{", '{\n  "abi": 1,'), "duplicate object key")
        plant(
            "an unimplemented schema keyword",
            lambda w: _json_edit(w / "spec/abi-v1/schema/abi.schema.json", lambda d: d.update({"if": {}})),
            "not implemented",
        )

        def collide(w: Path) -> None:
            _json_edit(w / abi, lambda d: _fn_entry(d, "chs_back_quote").update(name="chs_quote_identifier"))
            _edit(w / docs, "### chs_back_quote\n", "### chs_quote_identifier\n")

        def reuse_off(w: Path) -> None:
            _json_edit(w / sdk, lambda d: d.update(reuse_v0_names=False))

        def collide_off(w: Path) -> None:
            collide(w)
            reuse_off(w)

        plant(
            "a v0 name reused with a different signature while reuse_v0_names is false",
            collide_off,
            "reuses a v0 name with a different signature",
        )

        def collide_on(w: Path) -> None:
            collide(w)
            _json_edit(w / sdk, lambda d: d.update(reuse_v0_names=True))

        plant("the same reuse while reuse_v0_names is true", collide_on, None, ("--write", "--check"))

        def no_tombstone(w: Path) -> None:
            _json_edit(
                w / abi,
                lambda d: d.update(functions=[f for f in d["functions"] if f["name"] != abimodel.TOMBSTONE]),
            )
            _drop_section(w / docs, abimodel.TOMBSTONE)
            _json_edit(w / sdk, lambda d: d.update(reuse_v0_names=True))

        plant("v0 names reused without the tombstone", no_tombstone, "without the chs_abi_revision tombstone")

        def wrong_tombstone(w: Path) -> None:
            _json_edit(w / abi, lambda d: d["constants"][abimodel.TOMBSTONE_CONSTANT].update(value=7))

        plant("a tombstone that does not return 1001", wrong_tombstone, "= 1001")
        plant(
            "a missing docs.md section",
            lambda w: _drop_section(w / docs, "chs_buf_len"),
            "no `### chs_buf_len` section",
        )
        plant(
            "a docs.md section for nothing",
            lambda w: _edit(w / docs, "### chs_buf_len\n", "### chs_nonexistent\n\nProse.\n\n### chs_buf_len\n"),
            "does not define",
        )
        plant(
            "prose that would close a C comment",
            lambda w: _edit(w / docs, "### chs_buf_len\n\n", "### chs_buf_len\n\nA */ inside.\n\n"),
            "cannot sit inside a C comment",
        )

        def firm_on_provisional(w: Path) -> None:
            # Nothing is provisional once the ABI is confirmed, so plant a
            # provisional handle (and its free, whose markers must match) with
            # a legend entry, and leave chs_schema_describe FIRM.
            def mutate(d: dict) -> None:
                d["handles"]["chs_schema"]["provisional"] = ["A99"]
                _fn_entry(d, "chs_schema_free")["provisional"] = ["A99"]

            _json_edit(w / abi, mutate)
            _json_edit(w / sdk, lambda d: d["provisional_markers"].update(A99="a planted marker"))

        plant(
            "a FIRM function on a provisional handle",
            firm_on_provisional,
            "references the provisional handle chs_schema",
        )
        plant(
            "an undefined provisional marker",
            lambda w: _json_edit(w / abi, lambda d: _fn_entry(d, "chs_shutdown").update(provisional=["A99"])),
            "'A99' has no entry",
        )
        plant(
            "a call that reads a handle but is not `shared`",
            lambda w: _json_edit(w / abi, lambda d: _fn_entry(d, "chs_preview_row").update(thread="handle_serial")),
            "its thread class must be `shared`",
        )
        plant(
            "a free that is not `handle_serial`",
            lambda w: _json_edit(w / abi, lambda d: _fn_entry(d, "chs_filter_free").update(thread="shared")),
            "a handle's free is thread class `handle_serial`",
        )
        plant(
            "`shared` on a call that takes no handle",
            lambda w: _json_edit(w / abi, lambda d: _fn_entry(d, "chs_quote_string").update(thread="shared")),
            "applies only to a call that takes a handle",
        )
        def drop_sibling(w: Path) -> None:
            def mutate(d: dict) -> None:
                del d["documents"]["row"]["schema"]["$defs"]["col"]["properties"]["stored_b64"]

            _json_edit(w / abi, mutate)

        plant("a byte field with no _b64 sibling", drop_sibling, "must be a standard-base64 string")

        def unlisted(w: Path) -> None:
            _json_edit(w / abi, lambda d: d["documents"]["row"]["byte_fields"].remove("cols[].wire"))

        plant("a _b64 member no byte_fields path names", unlisted, "but no byte_fields path names 'wire'")

        def no_rule(w: Path) -> None:
            def mutate(d: dict) -> None:
                d["documents"]["filter_result"]["schema"]["$defs"]["filter_error"].pop("allOf")

            _json_edit(w / abi, mutate)

        plant("a byte field whose object has no one-of-two rule", no_rule, "has no rule allowing exactly (or at most) one")
        plant(
            "a byte field that resolves to nothing",
            lambda w: _json_edit(w / abi, lambda d: d["documents"]["batch"]["byte_fields"].append("rows[].nowhere")),
            "does not resolve",
        )
        plant(
            "a thread class the model does not describe",
            lambda w: _json_edit(
                w / "spec/abi-v1/schema/abi.schema.json",
                lambda d: d["$defs"]["function"]["properties"]["thread"]["enum"].append("lockstep"),
            ),
            "differs from the classes model.py describes",
        )

        def needle(w: Path) -> None:
            (w / "scripts/abi-v1/emit" / "zz_selftest_needle.py").write_text(
                "from . import Output, banner\n\n\n"
                "def outputs(model):\n"
                "    lit = '\"' + 'ab' * 32 + '\"'\n"
                "    return [Output('go/internal/abi1/selftest_gen.go', content=f'// {banner(model)}\\n"
                "package abi1\\n\\nconst k = {lit}\\n')]\n"
            )

        plant(
            "a generated binding file matching a verification needle",
            needle,
            "verification needle",
            ("--write", "--check"),
        )

        def stale(w: Path) -> None:
            fp = jcs.fingerprint((w / abi).read_bytes())
            p = w / "go/internal/abi1/old_gen.go"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"// {emit.BANNER_PREFIX} (CHS_ABI_FINGERPRINT {fp}) — DO NOT EDIT\npackage abi1\n")

        plant("a stale generated file", stale, "stale")
        plant("--write removes a stale generated file", stale, None, ("--write", "--check"))

        # --render writes an emitter's build-time files, and only under --out.
        work = Path(tmp) / "render"
        shutil.copytree(pristine, work)
        (work / "scripts/abi-v1/emit" / "zz_selftest_render.py").write_text(
            "def outputs(model):\n    return []\n\n\n"
            "def render_files(model):\n    return {'sub/stub.c': '/* ' + model.fingerprint + ' */\\n'}\n"
        )
        out_dir = Path(tmp) / "render-out"
        rc, log = _run(work, "--render", "zz_selftest_render", "--out", str(out_dir))
        made = out_dir / "sub" / "stub.c"
        if rc or not made.is_file() or jcs.fingerprint((work / abi).read_bytes()) not in made.read_text():
            fails.append(f"--render did not write the emitter's build-time file:\n{log}")
        rc, log = _run(work, "--check")
        if rc:
            fails.append(f"an emitter with only build-time files broke --check:\n{log}")
        (work / "scripts/abi-v1/emit" / "zz_selftest_render.py").write_text(
            "def outputs(model):\n    return []\n\n\ndef render_files(model):\n    return {'../escape.c': ''}\n"
        )
        rc, log = _run(work, "--render", "zz_selftest_render", "--out", str(out_dir))
        if rc == 0 or "escapes the output directory" not in log:
            fails.append(f"--render wrote outside --out:\n{log}")
    return fails


def _selftest_v2() -> list[str]:
    """ABI v2 beside ABI v1 in one tree: neither major's --write or --check
    reads, flags or deletes the other's outputs, and every generation-2 rule
    gen.py enforces refuses a planted violation."""
    fails: list[str] = []
    _, outs1 = build(ROOT, 1)
    _, outs2 = build(ROOT, 2)
    v1_paths = sorted({o.path for o in outs1})
    v2_paths = sorted({o.path for o in outs2})
    v2 = abimodel.spec(2)
    abi, schema, sdk, docs = v2.abi_json, v2.abi_schema, v2.sdk_json, v2.docs_md
    go_major = binding_majors(ROOT)["go"]
    with tempfile.TemporaryDirectory(prefix="abi-v2-selftest-") as tmp:
        pristine = Path(tmp) / "pristine"
        _copy_inputs(ROOT, pristine, outs1 + outs2, extra=(v2.dir, abimodel.FETCH_CONSTANTS_JSON))

        # The two majors share one tree and never touch each other's outputs.
        v1_before = _tree_digest(pristine, v1_paths)
        rc, log = _run(pristine, "--major", "2", "--write")
        if rc:
            return [f"--major 2 --write failed on a copy of the tree:\n{log}"]
        if _tree_digest(pristine, v1_paths) != v1_before:
            fails.append("--major 2 --write changed an ABI v1 output")
        v2_first = _tree_digest(pristine, v2_paths)
        rc, log = _run(pristine, "--major", "2", "--write")
        if rc or _tree_digest(pristine, v2_paths) != v2_first:
            fails.append("--major 2 --write run twice did not produce byte-identical outputs")
        rc, log = _run(pristine, "--check")
        if rc:
            fails.append(f"ABI v1's --check refused a tree that also holds ABI v2's outputs:\n{log}")
        rc, log = _run(pristine, "--write")
        if rc or not all((pristine / p).is_file() for p in v2_paths) or _tree_digest(pristine, v2_paths) != v2_first:
            fails.append(f"ABI v1's --write removed or changed an ABI v2 output:\n{log}")
        rc, log = _run(pristine, "--major", "2", "--check")
        if rc:
            return fails + [f"--major 2 --check refused what --major 2 --write had just written:\n{log}"]

        n = 0

        def plant(what: str, mutate, expect: str | None, runs=(("--major", "2", "--check"),)) -> None:
            nonlocal n
            n += 1
            work = Path(tmp) / f"plant-{n}"
            shutil.copytree(pristine, work)
            try:
                mutate(work)
            except AssertionError as e:
                fails.append(f"v2 plant {n} ({what}): could not be planted: {e}")
                return
            rc, log = (0, "")
            for argv in runs:
                rc, log = _run(work, *argv)
            if expect is None:
                if rc != 0:
                    fails.append(f"v2 plant {n} ({what}): expected a pass, it failed:\n{log}")
            elif rc == 0:
                fails.append(f"v2 plant {n} ({what}): passed; it must refuse")
            elif expect not in log:
                fails.append(f"v2 plant {n} ({what}): refused, but not for {expect!r}:\n{log}")

        plant(
            "a hand edit to the v2 header",
            lambda w: _edit(w / "include/v2/chtypes.h", "\n", "\n/* hand */\n"),
            "include/v2/chtypes.h",
        )

        def stale(major: int):
            def mutate(w: Path) -> None:
                fp = jcs.fingerprint((w / abimodel.spec(major).abi_json).read_bytes())
                (w / f"stale-v{major}.txt").write_text(
                    f"# {emit.banner_prefix(major)} (CHS_ABI_FINGERPRINT {fp}) — DO NOT EDIT\n"
                )

            return mutate

        plant("a stale ABI v2 output", stale(2), "stale")
        plant("a stale ABI v2 output is not ABI v1's business", stale(2), None, (("--check",),))
        plant("a stale ABI v1 output is not ABI v2's business", stale(1), None)

        # The description says it is generation 2, in its schema and in the model.
        plant("abi 1 in the v2 description", lambda w: _json_edit(w / abi, lambda d: d.update(abi=1)), "abi.schema.json")

        def abi_one_unpinned(w: Path) -> None:
            _json_edit(w / abi, lambda d: d.update(abi=1))
            _json_edit(w / schema, lambda d: d["properties"].update(abi={"type": "integer", "minimum": 1}))

        plant("abi 1, with the schema no longer pinning it", abi_one_unpinned, "this is the description of ABI v2")

        def no_stability(w: Path) -> None:
            _json_edit(w / abi, lambda d: d.pop("stability"))
            _json_edit(w / schema, lambda d: d["required"].remove("stability"))

        plant("no stability, with the schema no longer requiring it", no_stability, "declares `stability`")

        # The rules are stated, every one.
        plant("no ## Rules section", lambda w: _edit(w / docs, "## Rules\n", ""), "no `## Rules` section")
        plant("a rule dropped", lambda w: _edit(w / docs, "(r4)", "(rX)", count=99), "does not state (r4)")

        # (r1) a growable function takes exactly one options document, a
        # function not marked growable takes no options document, and every input document is
        # a JSON object that closes every object and is taken by a function.
        def drop_param(fn_name: str, param: str):
            def mutate(d: dict) -> None:
                f = _fn_entry(d, fn_name)
                f["params"] = [p for p in f["params"] if p["name"] != param]

            return mutate

        plant(
            "(r1) a growable function with no options document",
            lambda w: _json_edit(w / abi, drop_param("chs_schema_create", "options")),
            "function chs_schema_create: is marked `growable`, so (r1) it takes exactly one options document "
            "(a bytes_in parameter whose content is input:<name>, naming an `inputs` entry with `options` true); "
            "it takes none",
        )
        plant(
            "(r1) a growable function with two options documents",
            lambda w: _json_edit(
                w / abi,
                lambda d: _fn_entry(d, "chs_schema_create")["params"].append(
                    {"name": "more", "kind": "bytes_in", "content": "input:filter_options"}
                ),
            ),
            "function chs_schema_create: is marked `growable`, so (r1) it takes exactly one options document "
            "(a bytes_in parameter whose content is input:<name>, naming an `inputs` entry with `options` true); "
            "it takes 2: options (input:schema_options), more (input:filter_options)",
        )
        plant(
            "(r1) a function not marked growable that takes an options document",
            lambda w: _json_edit(w / abi, lambda d: _fn_entry(d, "chs_schema_create").pop("growable")),
            "function chs_schema_create: takes the options document 'schema_options' (parameter 'options') but is "
            "not marked `growable`",
        )
        plant(
            "(r1) an options document that does not close its object",
            lambda w: _json_edit(w / abi, lambda d: d["inputs"]["filter_options"]["schema"].pop("additionalProperties")),
            "inputs.filter_options.schema does not close its object",
        )
        plant(
            "(r1) an open object nested in an input document",
            lambda w: _json_edit(
                w / abi,
                lambda d: d["inputs"]["server_profile"]["schema"]["properties"].update(settings={"type": "object"}),
            ),
            "inputs.server_profile.schema/properties/settings does not close its object",
        )
        plant(
            "(r1) a record whose unknown members take a schema instead of being refused",
            lambda w: _json_edit(
                w / abi,
                lambda d: d["inputs"]["server_profile"]["schema"].update(additionalProperties={"type": "string"}),
            ),
            "inputs.server_profile.schema does not close its object",
        )
        plant(
            "(r1) an input document that is not a JSON object",
            lambda w: _json_edit(w / abi, lambda d: d["inputs"]["filter_options"].update(schema={"type": "string"})),
            "inputs.filter_options.schema is not an object schema; (r1) an input document is a JSON object",
        )

        plant(
            "a stub's canned document that leaves out a required member",
            lambda w: _edit(
                w / "scripts" / "abi-v1" / "emit" / "_stubshared.py",
                '        "null_input": True,\n        "dup_dropped": False,\n        "null": False,\n',
                '        "null_input": True,\n        "null": False,\n',
            ),
            "NULL_INPUT_DOCS['row'] fails documents.row.schema: [\"$.cols[0]: missing required 'dup_dropped'\"",
        )

        def fixed_purpose(w: Path) -> None:
            def mutate(d: dict) -> None:
                drop_param("chs_schema_create", "options")(d)
                f = _fn_entry(d, "chs_schema_create")
                f.pop("growable")
                f["params"].insert(1, {"name": "profile", "kind": "bytes_in", "content": "input:server_profile"})
                del d["inputs"]["schema_options"]

            _json_edit(w / abi, mutate)
            _drop_section(w / docs, "input:schema_options")

        plant(
            "(r1) the positive control: a function not marked growable takes a document of fixed purpose",
            fixed_purpose,
            None,
            (("--major", "2", "--read-prose"), ("--major", "2", "--write"), ("--major", "2", "--check")),
        )

        def orphan(w: Path) -> None:
            _json_edit(
                w / abi,
                lambda d: d["inputs"].update(
                    orphan={"options": True, "schema": {"type": "object", "additionalProperties": False}}
                ),
            )
            _edit(w / docs, "### chs_abi_version\n", "### input:orphan\n\nProse.\n\n### chs_abi_version\n")

        plant("(r1) an input document no function takes", orphan, "inputs.orphan is taken by no function's bytes_in")
        plant(
            "(r1) an input content naming no input document",
            lambda w: _json_edit(
                w / abi,
                lambda d: [
                    p.update(content="input:nowhere")
                    for p in _fn_entry(d, "chs_schema_create")["params"]
                    if p["name"] == "options"
                ],
            ),
            "content 'input:nowhere' names no entry in inputs",
        )

        def not_growable_takes_none(w: Path) -> None:
            def mutate(d: dict) -> None:
                drop_param("chs_schema_create", "options")(d)
                _fn_entry(d, "chs_schema_create").pop("growable")
                del d["inputs"]["schema_options"]

            _json_edit(w / abi, mutate)
            _drop_section(w / docs, "input:schema_options")

        plant(
            "(r1) the positive control: a function not marked growable that takes no input document generates and "
            "checks, beside a growable one that takes exactly one",
            not_growable_takes_none,
            None,
            (("--major", "2", "--read-prose"), ("--major", "2", "--write"), ("--major", "2", "--check")),
        )

        # (r2) no result schema closes an object.
        plant(
            "(r2) a document schema closed to new fields",
            lambda w: _json_edit(w / abi, lambda d: d["documents"]["row"]["schema"].update(additionalProperties=False)),
            "documents.row.schema closes an object",
        )
        plant(
            "(r2) build_info closed to new fields",
            lambda w: _json_edit(
                w / abi,
                lambda d: d["build_info"]["schema"]["properties"]["capabilities"].update(additionalProperties=False),
            ),
            "build_info.schema/properties/capabilities closes an object",
        )

        # (r3) no described value takes the unknown(n) member's name.
        plant(
            "(r3) a vocabulary value spelled unknown",
            lambda w: _json_edit(w / abi, lambda d: d["enums"]["default_kind"]["values"].append({"value": "unknown"})),
            "enum default_kind: the value 'unknown' takes the name (r3) reserves",
        )
        plant(
            "(r3) an int32 value named *_UNKNOWN",
            lambda w: _json_edit(
                w / abi,
                lambda d: d["enums"]["chs_format"]["values"].append(
                    {"name": "CHS_FORMAT_UNKNOWN", "value": 99, "ch_name": "Unknown"}
                ),
            ),
            "enum chs_format: the value 'CHS_FORMAT_UNKNOWN' takes the name (r3) reserves",
        )

        # The init class follows the function (the Preamble's Initialization),
        # the schema pins the classes, and the header states each function's.
        def set_init(fn_name: str, value):
            def mutate(w: Path) -> None:
                _json_edit(w / abi, lambda d: _fn_entry(d, fn_name).update(init=value))

            return mutate

        plant(
            "(init) a handshake call marked `required`",
            set_init("chs_abi_version", "required"),
            "function chs_abi_version: init class must be `any`, not `required`: it is class `handshake`",
        )
        plant(
            "(init) chs_initialize marked `required`",
            set_init("chs_initialize", "required"),
            "function chs_initialize: init class must be `any`, not `required`: it is process setup itself",
        )
        plant(
            "(init) a free marked `required`",
            set_init("chs_schema_free", "required"),
            "function chs_schema_free: init class must be `any`, not `required`: it returns no chs_status",
        )
        plant(
            "(init) an error accessor marked `required`",
            set_init("chs_error_message", "required"),
            "function chs_error_message: init class must be `any`, not `required`: it returns no chs_status",
        )
        plant(
            "(init) a status call marked `any` whose section does not say it is valid before chs_initialize",
            set_init("chs_type_validate", "any"),
            "function chs_type_validate: init class `any`, but it returns a status and its section does not say",
        )

        def said(w: Path) -> None:
            _edit(w / docs, "### chs_type_validate\n\n", "### chs_type_validate\n\nIt is valid before `chs_initialize`. ")

        plant(
            "(init) a `required` call whose section says it is valid before chs_initialize",
            said,
            "function chs_type_validate: its section says it is valid before `chs_initialize`, so its init class is `any`",
        )

        def said_and_any(w: Path) -> None:
            said(w)
            set_init("chs_type_validate", "any")(w)

        plant(
            "(init) the positive control: a status call marked `any` whose section says it is valid before "
            "chs_initialize generates and checks",
            said_and_any,
            None,
            (("--major", "2", "--write"), ("--major", "2", "--check")),
        )
        plant(
            "(init) a `required` call that cannot return CHS_INVALID_ARGUMENT",
            lambda w: _json_edit(w / abi, lambda d: _fn_entry(d, "chs_discover_query")["may_return"].remove("CHS_INVALID_ARGUMENT")),
            "function chs_discover_query: init class `required` refuses with CHS_INVALID_ARGUMENT",
        )
        plant(
            "(init) a function with no init class",
            lambda w: _json_edit(w / abi, lambda d: _fn_entry(d, "chs_schema_create").pop("init")),
            "abi.schema.json",
        )
        plant("(init) an init class the schema does not define", set_init("chs_schema_create", "sometimes"), "abi.schema.json")

        def init_enum_drift(w: Path) -> None:
            _json_edit(w / schema, lambda d: d["$defs"]["function"]["properties"]["init"]["enum"].append("lazy"))

        plant("(init) the schema's init enum differs from model.py's classes", init_enum_drift, "the init enum")

        def header_disagrees(w: Path) -> None:
            _edit(w / "include/v2/chtypes.h", "Init: required.", "Init: any.")

        plant(
            "(init) the header states another init class than the description",
            header_disagrees,
            "include/v2/chtypes.h: differs from the generator's output",
        )

        # A document member bound to a vocabulary (F2): the binding names a vocabulary the description
        # defines, and the member's enum is drawn from it.
        def batch_prop(d: dict, name: str) -> dict:
            return d["documents"]["batch"]["schema"]["properties"][name]

        plant(
            "(vocabulary) a member bound to an enum the description does not define",
            lambda w: _json_edit(w / abi, lambda d: batch_prop(d, "outcome").update(vocabulary="batch_verdict")),
            "`vocabulary` names 'batch_verdict', which is not a string vocabulary",
        )
        plant(
            "(vocabulary) a member's enum lists a value its vocabulary lacks",
            lambda w: _json_edit(w / abi, lambda d: batch_prop(d, "outcome")["enum"].append("maybe")),
            "is not drawn from the `batch_outcome` vocabulary's values",
        )
        plant(
            "(required) a required member no property describes",
            lambda w: _json_edit(w / abi, lambda d: d["documents"]["batch"]["schema"]["required"].append("rows_lost")),
            "requires 'rows_lost', which no property describes",
        )

        # When a member is there: abi.json's required members, conditions.json
        # and docs.md cannot disagree, and nothing is left without an answer.
        cond = v2.conditions_json

        def batch_row(d: dict) -> dict:
            return d["documents"]["batch"]["schema"]["$defs"]["row"]

        def in_abi(fn):
            return lambda w: _json_edit(w / abi, fn)

        def in_cond(fn):
            return lambda w: _json_edit(w / cond, fn)

        def of_row(d: dict) -> dict:
            return d["objects"]["batch"]["rows[]"]["presence"]

        def loosen_err(d: dict) -> None:
            rule = next(r for r in batch_row(d)["allOf"] if {"required": ["err"]} in r["oneOf"])
            rule["oneOf"] = abimodel.byte_rule("err", "_b64", False)["oneOf"]

        for what, mutate, expect in (
            ("a member required and conditional", in_abi(lambda d: batch_row(d)["required"].append("reason")), "gives it a condition"),
            ("a required member made optional", in_abi(lambda d: batch_row(d)["required"].remove("input_span")), "does not say when it is there"),
            ("a byte string's two forms made optional", in_abi(loosen_err), "`err` is not required"),
            ("a member with no condition", in_cond(lambda d: of_row(d).pop("reason")), "does not say when it is there"),
            ("a condition for no member", in_cond(lambda d: of_row(d).update(rows_lost="declined")), "which the schema does not have"),
            ("a member naming no condition", in_cond(lambda d: of_row(d).update(reason="nope")), "`conditions` does not have"),
            ("a condition nothing uses", in_cond(lambda d: d["conditions"].update(z={"call": "x", "text": "y"})), "nothing uses it"),
            ("an object that is not there", in_cond(lambda d: d["objects"]["batch"].update({"rowz[]": {}})), "no object is at"),
            (
                "a condition on a value the member never holds",
                in_cond(lambda d: d["conditions"]["refused"]["iff"][0].update({"in": ["refused"]})),
                "never holds",
            ),
            (
                "a null with no condition",
                in_cond(lambda d: d["objects"]["batch"]["framing"]["null_when"].pop("container")),
                "`container` may be null",
            ),
            (
                "a condition for a null the type refuses",
                in_cond(lambda d: d["objects"]["batch"][""]["null_when"].update(rows="not_observable")),
                "whose type admits no null",
            ),
            ("no conditions.json", lambda w: (w / cond).unlink(), "conditions.json"),
            (
                "a claim of presence in the prose",
                lambda w: _edit(w / docs, "`outcome` is a `row_outcome` value", "`outcome` is always present, a `row_outcome` value"),
                "say here only what it means",
            ),
            *(
                (
                    f"a sentence on presence that nobody read: {claim!r} in {section or 'the Preamble'}",
                    lambda w, claim=claim, section=section: _edit(
                        w / docs, f"### {section}\n\n" if section else "## Preamble\n\n",
                        (f"### {section}\n\n" if section else "## Preamble\n\n") + claim + " ",
                    ),
                    "compare it with them",
                )
                for section, claim in (
                    ("document:batch", "`rows_cut` is there on every batch."),
                    ("document:batch", "Every batch has `rows_cut`."),
                    ("document:batch", "`rows_cut` is always written."),
                    ("document:batch", "`rows_cut` is required."),
                    ("document:batch", "`rows_cut` is in every document."),
                    ("document:batch", "A batch without a filter has no `rows_cut`."),
                    ("document:batch", "`rows_cut` is missing only without a filter."),
                    ("document:batch", "A reader can count on `rows_cut`."),
                    ("chs_preview_batch", "The batch document's `rows_cut` is always present."),
                    ("refusal_site", "`refused_row` is always present."),
                    ("input:insert_options", "`cancel` is always present."),
                    ("input:insert_options", "Every options document has `cancel`."),
                    ("", "`rows_cut` is always present in a batch."),
                )
            ),
            (
                "a condition changed under a sentence that names its member",
                in_cond(
                    lambda d: d["conditions"]["partitions_counted"].update(text="the library counted the partitions")
                ),
                "a sentence about `partition_count`",
            ),
            (
                "a read sentence that is gone",
                lambda w: _json_edit(w / v2.presence_read_json, lambda d: d.update({"0" * 16: "document:batch: gone"})),
                "is no sentence of",
            ),
            ("no presence-read.json", lambda w: (w / v2.presence_read_json).unlink(), "presence-read.json: unreadable"),
            (
                "a changed condition whose tables were not regenerated",
                in_cond(lambda d: d["conditions"]["wire"].update(text="the format is a text one")),
                "docs/reference/abi-v2.md: differs",
            ),
            (
                "an `iff`'s value list narrowed, its text kept",
                in_cond(lambda d: d["conditions"]["refused"]["iff"][0].update({"in": ["rejected"]})),
                "conditions.refused: the text is",
            ),
            (
                "an `only_if`'s value list narrowed, its text kept",
                in_cond(lambda d: d["conditions"]["engine"]["only_if"][0].update({"in": ["accepted"]})),
                "conditions.engine: the text is",
            ),
            (
                "a condition's text changed, its test kept",
                in_cond(lambda d: d["conditions"]["declined"].update(text="`code` is negative")),
                "conditions.declined: the text is",
            ),
            (
                "an `iff`'s text that adds a second condition",
                in_cond(lambda d: d["conditions"]["stored"].update(text="`is_stored` is true and the call asks for it")),
                "conditions.stored: the text is",
            ),
            (
                "a string test on an integer member",
                in_cond(lambda d: d["conditions"]["declined"].update(iff=[{"member": "code", "in": ["rejected"]}], text="`code` is `rejected`")),
                "`code` never holds ['rejected']",
            ),
            (
                "a condition that cites a rule nothing lists",
                in_cond(lambda d: d["conditions"]["refused"].update(rule="doc.no_such_rule")),
                "rules: 'doc.no_such_rule' is cited and not listed",
            ),
            (
                "a rule cited in the prose that nothing lists",
                lambda w: _edit(w / docs, "[`insert.where_block_throw`]", "[`insert.where_block_thrown`]"),
                "rules: 'insert.where_block_thrown' is cited and not listed",
            ),
            ("a listed rule nothing cites", in_cond(lambda d: d["rules"].append("zz.unused")), "nothing cites 'zz.unused'"),
        ):
            plant(f"(members) {what}", mutate, expect)

        def reword(w: Path) -> None:
            in_cond(lambda d: d["conditions"]["wire"].update(text="the format is a text one"))(w)

        before = jcs.fingerprint((pristine / abi).read_bytes())
        work = Path(tmp) / "reworded"
        shutil.copytree(pristine, work)
        reword(work)
        _run(work, "--major", "2", "--read-prose")
        rc, log = _run(work, "--major", "2", "--write")
        if rc or before not in log or "the format is a text one" not in (work / "docs/reference/abi-v2.md").read_text(encoding="utf-8"):
            fails.append(f"a reworded condition did not reach the tables, or moved the fingerprint:\n{log}")

        # (r4) generation 1's published codes keep their names and numbers.
        def renumber(d: dict) -> None:
            for v in d["enums"]["chs_status"]["values"]:
                if v["name"] == "CHS_INTERNAL":
                    v["value"] = 5

        plant("(r4) a published status renumbered", lambda w: _json_edit(w / abi, renumber), "CHS_INTERNAL = 4 is published")
        plant(
            "(r4) a published error code dropped",
            lambda w: _json_edit(w / sdk, lambda d: d["errors"]["codes"].pop("artifact_corrupt")),
            "errors.codes artifact_corrupt = 'CHTYPES_ARTIFACT_CORRUPT' is published",
        )
        plant(
            "(r4) a published error code reused",
            lambda w: _json_edit(w / sdk, lambda d: d["errors"]["codes"].update(later="CHTYPES_ARTIFACT_CORRUPT")),
            "reuses the published code 'CHTYPES_ARTIFACT_CORRUPT'",
        )
        # (r4) the fetch table: listed in sdk.json, equal to the fetch constants,
        # and held to the committed baseline of what releases published.
        fetch_json = abimodel.FETCH_CONSTANTS_JSON
        baseline = v2.published_fetch_codes_json
        plant(
            "(r4) a published fetch code dropped from both the fetch constants and sdk.json",
            lambda w: (
                _json_edit(w / sdk, lambda d: d["errors"]["fetch_codes"].pop("CHTYPES_SOURCE_RETIRED")),
                _json_edit(w / fetch_json, lambda d: d["errors"].pop("CHTYPES_SOURCE_RETIRED")),
            ),
            "CHTYPES_SOURCE_RETIRED = 10 is published",
        )
        plant(
            "(r4) a published fetch code's exit status renumbered in both files",
            lambda w: (
                _json_edit(w / sdk, lambda d: d["errors"]["fetch_codes"].update(CHTYPES_CACHE_UNUSABLE=11)),
                _json_edit(w / fetch_json, lambda d: d["errors"].update(CHTYPES_CACHE_UNUSABLE=11)),
            ),
            "CHTYPES_CACHE_UNUSABLE = 9 is published",
        )
        plant(
            "(r4) a new fetch code takes a published exit status",
            lambda w: (
                _json_edit(w / sdk, lambda d: d["errors"]["fetch_codes"].update(CHTYPES_BRAND_NEW=9)),
                _json_edit(w / fetch_json, lambda d: d["errors"].update(CHTYPES_BRAND_NEW=9)),
            ),
            "CHTYPES_BRAND_NEW takes exit status 9, which a published code has",
        )
        plant(
            "(r4) a fetch code in the fetch constants missing from sdk.json",
            lambda w: _json_edit(w / sdk, lambda d: d["errors"]["fetch_codes"].pop("CHTYPES_SOURCE_FORBIDDEN")),
            "errors.fetch_codes does not list CHTYPES_SOURCE_FORBIDDEN",
        )
        plant(
            "(r4) a fetch code in sdk.json the fetch constants do not define",
            lambda w: _json_edit(w / sdk, lambda d: d["errors"]["fetch_codes"].update(CHTYPES_INVENTED=12)),
            "errors.fetch_codes lists CHTYPES_INVENTED",
        )
        plant(
            "(r4) an exit status in sdk.json that differs from the fetch constants",
            lambda w: _json_edit(w / sdk, lambda d: d["errors"]["fetch_codes"].update(CHTYPES_SOURCE_FORBIDDEN=7)),
            "errors.fetch_codes CHTYPES_SOURCE_FORBIDDEN = 7",
        )
        plant(
            "(r4) an errors.codes entry naming a code the fetch table lacks",
            lambda w: _json_edit(w / sdk, lambda d: d["errors"]["codes"].update(later="CHTYPES_NOT_A_FETCH_CODE")),
            "errors.codes later = 'CHTYPES_NOT_A_FETCH_CODE' is not in errors.fetch_codes",
        )
        plant(
            "(r4) the published-codes baseline unreadable",
            lambda w: (w / baseline).unlink(),
            "(r4) compares the fetch table",
        )
        plant(
            "(r4) generation 1's description unreadable",
            lambda w: (w / abimodel.spec(1).abi_json).unlink(),
            "(r4) compares against generation 1's published codes",
        )

        # spec/binding-majors.json decides which major a binding's emitter runs
        # for, and --check agrees with it in both directions.
        # Each plant moves only the bindings it names: the rest keep the map
        # this commit carries, whichever bindings have converted.
        real_map = dict(binding_majors(ROOT).by_binding)

        def set_map(**over):
            def mutate(w: Path) -> None:
                doc = dict(real_map)
                doc.update(over)
                (w / bmajors.MAP).write_text(json.dumps({k: v for k, v in doc.items() if v is not None}) + "\n")

            return mutate

        flipped = 1 if go_major == 2 else 2
        plant(
            f"the map moves go to ABI v{flipped} without regenerating: ABI v{flipped} misses its Go layer",
            set_map(go=flipped),
            "missing; run",
            (("--major", str(flipped), "--check"),) if flipped != 1 else (("--check",),),
        )
        plant(
            f"the map moves go to ABI v{flipped} without regenerating: ABI v{go_major}'s Go layer is stale",
            set_map(go=flipped),
            "stale",
            (("--major", str(go_major), "--check"),) if go_major != 1 else (("--check",),),
        )
        plant(
            "the map moves go and both majors regenerate: both agree again",
            set_map(go=flipped),
            None,
            (("--write",), ("--major", "2", "--write"), ("--check",), ("--major", "2", "--check")),
        )
        # An emitter that generates only for ABI v1, given ABI v2 by the map: the
        # plant strips python's emitter back to ABI v1 in the copy, so it holds
        # whichever bindings have converted at this commit.
        def python_v1_only(w: Path) -> None:
            _edit(w / "scripts/abi-v1/emit/python.py", "\nMAJORS = (1, 2)\n", "\nMAJORS = (1,)\n")
            set_map(python=2)(w)

        plant(
            "the map gives python a major its emitter does not generate for",
            python_v1_only,
            "spec/binding-majors.json says python speaks ABI v2, but emit/python.py generates only for",
        )
        plant("the map leaves a binding out", set_map(rust=None), "missing binding 'rust'")

        # Locking drops the UNSTABLE notes, and the outputs follow the description.
        def lock(w: Path) -> None:
            _json_edit(w / abi, lambda d: d.update(stability="locked"))

        plant("a locked description generates and checks", lock, None, (("--major", "2", "--write"), ("--major", "2", "--check")))
        work = Path(tmp) / "locked"
        shutil.copytree(pristine, work)
        lock(work)
        rc, log = _run(work, "--major", "2", "--write")
        header = (work / "include/v2/chtypes.h").read_text(encoding="utf-8")
        page = (work / "docs/reference/abi-v2.md").read_text(encoding="utf-8")
        if rc or " * UNSTABLE: " in header or "| stability             | locked" not in page:
            fails.append(f"a locked description still generated the UNSTABLE notes, or no `locked` row:\n{log}")
        if " * UNSTABLE: " not in (pristine / "include/v2/chtypes.h").read_text(encoding="utf-8"):
            fails.append("the unstable description's header carries no UNSTABLE note")
    return fails


def _selftest_v2_export_members(model: abimodel.Model) -> list[str]:
    """Generation 2's export members, judged by the description's own schemas,
    never by a list of ours: the batch document's row map (`row_spans`,
    `row_positions`) and `export_declined` are mutually exclusive, so every
    pair of them is refused and each alone is accepted; and insert_options'
    `memory_limit_bytes` takes a decimal string, absent and "0" included, and
    refuses a sign, a leading zero, more than 18 digits and a JSON number."""
    if "row_positions" not in model.documents["batch"].schema.get("properties", {}):
        return []
    fails = []
    batch = model.documents["batch"].schema
    base = {
        "outcome": "accepted",
        "code": 0,
        "err": "",
        "rows": [],
        "rows_read": 0,
        "rows_skipped": 0,
        "transformed": [],
        "unsupported_settings": [],
        "unconsumed": [],
        "framing": {"bom_skipped": None, "container": None, "header": None},
    }
    members = {
        "row_spans": [],
        "row_positions": [],
        "export_declined": "x",
        "export_declined_b64": "eA==",
    }
    if abimodel.validate(base, batch):
        fails.append(f"export members: the base batch document is refused: {abimodel.validate(base, batch)}")
        return fails
    for name, value in members.items():
        extra = {"export_declined_reason": "export-batch-not-accepted"} if name.startswith("export_declined") else {}
        if abimodel.validate({**base, name: value, **extra}, batch):
            fails.append(f"export members: a batch document with {name} alone was refused")
    names = list(members)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            doc = {**base, a: members[a], b: members[b], "export_declined_reason": "export-batch-not-accepted"}
            if not abimodel.validate(doc, batch):
                fails.append(f"export members: a batch document with both {a} and {b} was accepted")
    opts = model.inputs["insert_options"].schema
    for good in ({}, {"memory_limit_bytes": "0"}, {"memory_limit_bytes": "1"}, {"memory_limit_bytes": "9" * 18}):
        if abimodel.validate(good, opts):
            fails.append(f"memory_limit_bytes: {good!r} was refused")
    for bad in ("01", "-1", "+1", "1" * 19, "", "1.5"):
        if not abimodel.validate({"memory_limit_bytes": bad}, opts):
            fails.append(f"memory_limit_bytes: {bad!r} was accepted")
    if not abimodel.validate({"memory_limit_bytes": 1}, opts):
        fails.append("memory_limit_bytes: a JSON number was accepted")
    return fails


def _selftest_v2_conditions(model: abimodel.Model) -> list[str]:
    """conditions.py's reading of a document: every `iff` condition broken in
    both directions is found, an `only_if` or `call` one never is, and a value a
    later library adds suspends the test."""
    schema, facts = model.documents["batch"].schema, model.conditions
    fails = []

    def doc() -> dict:
        row = {"outcome": "accepted", "code": 0, "err": "", "input_span": {"off": 0, "len": 1}}
        row |= {"verdict": "t", "verdict_code": 0, "verdict_err": "", "partition_id": "1"}
        row |= {"cols": [], "transformed": []}
        return {
            "outcome": "accepted",
            "code": 0,
            "err": "",
            "rows": [row],
            "rows_read": 1,
            "rows_skipped": 0,
            "rows_passed": 1,
            "rows_cut": 0,
            "unsupported_settings": [],
            "unconsumed": [],
            "transformed": [],
            "framing": {"bom_skipped": None, "container": None, "header": None},
        }

    def broken(fn) -> list[str]:
        d = doc()
        fn(d, d["rows"][0])
        return conds.violations(d, "batch", schema, facts)

    if abimodel.validate(doc(), schema):
        fails.append(f"conditions: the sample document is refused: {abimodel.validate(doc(), schema)}")
    cases = [
        ("the sample", lambda d, r: None, None),
        ("a reason on an accepted row", lambda d, r: r.update(reason="x"), "rows[0].reason: there"),
        ("a decline without its reason", lambda d, r: r.update(code=-2), "rows[0].reason: absent"),
        ("a filter and a row without its verdict", lambda d, r: r.pop("verdict"), "rows[0].verdict: absent"),
        ("a verdict and no filter", lambda d, r: (d.pop("rows_passed"), d.pop("rows_cut")), "rows[0].verdict: there"),
        ("a refusal without its site", lambda d, r: d.update(outcome="rejected", code=1), "$.refused_at: absent"),
        ("a site without a refusal", lambda d, r: d.update(refused_at="call"), "$.refused_at: there"),
        ("a row number without a row", lambda d, r: d.update(refused_row=0), "$.refused_row: there"),
        ("an export without its columns", lambda d, r: d.update(row_spans=[None]), "$.export_columns: absent"),
        ("a declined export without its id", lambda d, r: d.update(export_declined_b64="eA=="), "$.export_declined_reason: absent"),
        ("a `d` with ClickHouse's code and no id", lambda d, r: r.update(verdict="d", verdict_code=27), None),
        ("a `partition_id` on a row the filter cuts", lambda d, r: r.update(verdict="f"), None),
        ("a missing `partition_count`", lambda d, r: None, None),
        ("an outcome a later library adds", lambda d, r: d.update(outcome="later", refused_at="call"), None),
    ]
    for what, fn, want in cases:
        got = broken(fn)
        if bool(got) != bool(want) or (want and not any(want in g for g in got)):
            fails.append(f"conditions: {what}: expected {want!r}, found {got}")
    return fails


def selftest() -> int:
    fails = _selftest_jcs() + _selftest_validator()
    if not fails:
        try:
            m = abimodel.load(ROOT)
            fails += _selftest_build_info(m)
            fails += _selftest_byte_strings(m)
        except abimodel.ModelError as e:
            fails += [f"the tree's own description does not load: {p}" for p in e.problems]
    if not fails:
        fails += _selftest_tree()
    if not fails:
        fails += _selftest_v2()
    if not fails:
        try:
            m2 = abimodel.load(ROOT, 2)
            fails += _selftest_v2_export_members(m2) + _selftest_v2_conditions(m2)
        except abimodel.ModelError as e:
            fails += [f"the tree's ABI v2 description does not load: {p}" for p in e.problems]
    for f in fails:
        print(f"gen.py --selftest: FAIL {f}", file=sys.stderr)
    if fails:
        return 1
    print(
        "gen.py --selftest: ok: RFC 8785 vectors and refusals, the schema validator, --write deterministic, "
        "the byte_strings rule, and every planted drift, schema, JCS, D1.3, tombstone, docs, prose, marker, thread-class, "
        "byte-field, needle and stale case refused; and ABI v2 beside it: neither major touches the other's outputs, "
        "and every generation-2 rule (abi == major, stability, the Rules section, r1 both ways with a positive "
        "control, r2, r3, r4) refused; and "
        "spec/binding-majors.json: a binding moved without regenerating is caught in both majors, a binding given a "
        "major its emitter lacks and a map missing a binding are refused, and regenerating both makes them agree"
    )
    return 0


# ---------------------------------------------------------------------- main


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="regenerate every output")
    mode.add_argument("--check", action="store_true", help="fail on any drift (CI)")
    mode.add_argument(
        "--read-prose",
        action="store_true",
        help="print each sentence about a document's member that is new or whose tables changed, with what the tables say, and record it as read",
    )
    mode.add_argument("--fingerprint", action="store_true", help="print CHS_ABI_FINGERPRINT")
    mode.add_argument(
        "--extract-v0",
        action="store_true",
        help="rewrite the major's v0-symbols.json (spec/abi-v1/v0-symbols.json by default) from git tags",
    )
    mode.add_argument("--selftest", action="store_true", help="prove every refusal fires, for every major")
    mode.add_argument(
        "--render",
        metavar="EMITTER",
        help="write emit/EMITTER.py's build-time (never committed) files under --out, e.g. the test stub's source",
    )
    ap.add_argument("--out", type=Path, help="the directory --render writes into")
    ap.add_argument(
        "--major",
        type=int,
        choices=abimodel.MAJORS,
        help="the ABI major to generate: its description under spec/abi-vN/ and its own outputs (default 1)",
    )
    args = ap.parse_args(argv)

    if args.selftest:
        if args.major is not None:
            ap.error("--selftest proves every major at once; drop --major")
        return selftest()
    major = args.major or 1
    sp = abimodel.spec(major)
    if args.render:
        if args.out is None:
            ap.error("--render needs --out DIR")
        try:
            written = render(ROOT, args.render, args.out, major)
        except (abimodel.ModelError, ProseError, ValueError) as e:
            for p in getattr(e, "problems", [str(e)]):
                print(f"gen.py --render: {p}", file=sys.stderr)
            return 1
        for p in written:
            print(p)
        return 0
    if args.extract_v0:
        extract_v0(ROOT, major)
        return 0
    if args.read_prose:
        if major == 1:
            ap.error("--read-prose needs --major 2: generation 1 has no tables of presence")
        try:
            read_prose(ROOT, major)
        except abimodel.ModelError as e:
            for p in e.problems:
                print(f"gen.py --read-prose: {p}", file=sys.stderr)
            return 1
        return 0
    if args.fingerprint:
        try:
            print(jcs.fingerprint((ROOT / sp.abi_json).read_bytes()))
        except (OSError, jcs.JCSError) as e:
            print(f"gen.py: {sp.abi_json}: {e}", file=sys.stderr)
            return 1
        return 0
    if args.write:
        try:
            removed = write(ROOT, major)
        except abimodel.ModelError as e:
            for p in e.problems:
                print(f"gen.py --write: {p}", file=sys.stderr)
            return 1
        except ProseError as e:
            print(f"gen.py --write: {e}", file=sys.stderr)
            return 1
        for p in removed:
            print(f"gen.py --write: removed stale {p}")
        problems = check(ROOT, major)
        for p in problems:
            print(f"gen.py --write: {p}", file=sys.stderr)
        if problems:
            return 1
        print(f"gen.py --write: ok ({jcs.fingerprint((ROOT / sp.abi_json).read_bytes())})")
        return 0
    problems = check(ROOT, major)
    for p in problems:
        print(f"gen.py --check: {p}", file=sys.stderr)
    if problems:
        print(f"gen.py --check: {len(problems)} problem(s)", file=sys.stderr)
        return 1
    print(f"gen.py --check: ok: every output matches {sp.dir}/ ({jcs.fingerprint((ROOT / sp.abi_json).read_bytes())})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
