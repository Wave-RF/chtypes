#!/usr/bin/env python3
"""Keep the ways round that docs/limitations.md prints, and their cases, together.

A way round is advice a reader will follow without checking it, so each one the
page prints is a case in docs/workarounds.json that scripts/run-workarounds.py
runs against the library and a real server. This script needs neither: it checks
that the page and the case file name each other. The page says which case set a
block stands on with a comment, in the block or alone just above it:

    <!-- way-round: <place>, ... -->  advice; its statements have cases
    <!-- cases: <place>, ... -->      not advice, but its statements have cases
    <!-- no-way-round: <why> -->      reads like advice and has nothing to run

A case belongs to the limits page unless it names another in `page`. On that
other page only the marked blocks are held to their cases; advice with no
comment is looked for on the limits page alone.

It fails on: a case whose place the page does not mark, a marked place with no
case, a case quoting words its place does not say, a block that reads like advice
and carries no comment, and a statement in a `way-round` block that no case of
that block runs or quotes.

    scripts/check-workarounds.py             check this tree
    scripts/check-workarounds.py --selftest  plant each fault and see it caught
"""

import importlib.util
import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME = "docs/limitations.md"
CASES = ROOT / "docs" / "workarounds.json"

MARKER = re.compile(r"<!--\s*(way-round|cases|no-way-round):\s*(.*?)\s*-->")
# The words this page has used to say what to do instead.
ADVICE = re.compile(
    r"workaround|until then|what to do|way round|\binstead\b|\bwrite\b|\bexport\b|\bname the\b|\bpass (?:it|the)\b"
    r"|preview such|\bcompile (?:the|such)\b|send only|safe forms|forms that answer|\buse (?:the|a)\b|\btreat\b"
    r"|\brefuse it yourself\b|\bprefer\b|\breplace it\b|\bto avoid\b|\bset `",
    re.IGNORECASE,
)
SPAN = re.compile(r"`([^`]+)`")
# A code span that reads as a statement: a call with an argument, or an equality.
STATEMENT = re.compile(r"\w\([^)]| = ")


def kinds():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("run_workarounds", ROOT / "scripts" / "run-workarounds.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return set(module.KINDS)


def blocks(page):
    """(first line, text) of each run of non-blank lines."""
    found, start, lines = [], 0, []
    for number, line in enumerate(page.split("\n") + [""], 1):
        if line.strip():
            start = start or number
            lines.append(line)
        elif lines:
            found.append((start, "\n".join(lines)))
            start, lines = 0, []
    return found


def marked(page):
    """(first line, text without comments, markers) of each block; a comment
    that is a block of its own belongs to the next block."""
    out, pending = [], []
    for start, text in blocks(page):
        markers = MARKER.findall(text)
        bare = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip()
        if not bare:
            pending += markers
            continue
        out.append((start, bare, pending + markers))
        pending = []
    if pending:
        out.append((0, "", pending))
    return out


def marked_pages(root):
    """Every page under docs that has a marker, by path. A page no case names is
    among them: its cases may be gone."""
    return {p.relative_to(root).as_posix() for p in (root / "docs").rglob("*.md") if MARKER.search(p.read_text(encoding="utf-8"))}


def check(page, doc, known_kinds, others=None):
    """The faults, as lines. `page` is the limits page, `others` the text of
    every other page a case names, by path."""
    faults = []
    cases = doc.get("cases", [])
    if not cases:
        faults.append("the case file holds no case")
    ids = [c.get("id") for c in cases]
    faults += [f"two cases are called {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    by_place = {}  # (page, place) -> its cases
    for c in cases:
        by_place.setdefault((c.get("page", HOME), c.get("place")), []).append(c)
        if c.get("kind") not in known_kinds:
            faults.append(f"case {c.get('id')}: the runner has no kind {c.get('kind')!r}")
        if not c.get("expect"):
            faults.append(f"case {c.get('id')}: expects nothing")
        unknown = set(c.get("lines", [])) - set(doc.get("lines", []))
        if unknown:
            faults.append(f"case {c.get('id')}: runs on a line the file does not list: {sorted(unknown)}")
        if "rewrite" in c and not c.get("same"):
            faults.append(f"case {c.get('id')}: has a rewrite and claims nothing of it in `same`")
        if not c.get("quotes"):
            faults.append(f"case {c.get('id')}: quotes nothing from the page")

    pages = {HOME: page, **(others or {})}
    faults += [f"{name}: a case names this page and it is not there" for name in sorted({n for n, _ in by_place} - set(pages))]
    said = {}  # (page, place) -> the text of its blocks
    exempt = set(doc.get("not_statements", []))
    for name, start, text, markers in [(n, *block) for n, body in pages.items() for block in marked(body)]:
        where = f"line {start}" if name == HOME else f"{name} line {start}"
        if not markers:
            if name == HOME and ADVICE.search(text) and not text.startswith("#"):
                faults.append(f"{where}: reads like advice and has no comment: {ADVICE.search(text).group(0)!r}")
            continue
        places, advises = [], False
        for sort, value in markers:
            if sort == "no-way-round":
                if not value:
                    faults.append(f"{where}: no-way-round gives no reason")
                continue
            advises = advises or sort == "way-round"
            places += [p.strip() for p in value.split(",") if p.strip()]
        for place in places:
            said[name, place] = said.get((name, place), "") + "\n" + text
            if (name, place) not in by_place:
                faults.append(f"{where}: {place} has no case")
        if advises:
            runs = [c for p in places for c in by_place.get((name, p), [])]
            covered = [q for c in runs for q in c.get("quotes", [])]
            ran = {c.get(k) for c in runs for k in ("filter", "rewrite") if isinstance(c.get(k), str)}
            for span in SPAN.findall(text):
                if STATEMENT.search(span) and span not in exempt and span not in ran and not any(span in q for q in covered):
                    faults.append(f"{where}: no case runs or quotes `{span}`")

    for (name, place), group in by_place.items():
        if (name, place) not in said:
            faults.append(f"{place}: its cases have no place on the page {name}")
            continue
        for c in group:
            faults += [f"case {c.get('id')}: {place} does not say {q!r}" for q in c.get("quotes", []) if q not in said[name, place]]
    return faults


def selftest():
    page = "## T\n\nWrite `f(x)` instead. <!-- way-round: a -->\n\n<!-- cases: b -->\n\n| `g(y)` | refused |\n"
    case = {"id": "one", "place": "a", "kind": "k", "quotes": ["`f(x)`"], "expect": {"s": 1}}
    other = {"id": "two", "place": "b", "kind": "k", "quotes": ["`g(y)`"], "expect": {"s": 1}}
    good = [case, other]
    guide = "Write it out instead, unmarked.\n\nGive `h(z)`. <!-- way-round: c -->\n"
    away = {"id": "three", "page": "guide", "place": "c", "kind": "k", "quotes": ["`h(z)`"], "expect": {"s": 1}}
    plants = (
        ("a page and its cases agree", page, good, None),
        ("a case on another page is found there", page, good + [away], None),
        ("a case naming a page that is not there", page, good + [{**away, "page": "gone"}], "it is not there"),
        ("a case its page does not mark", page, good + [{**away, "place": "d"}], "no place on the page"),
        ("a case another page does not say", page, good + [{**away, "quotes": ["`f(x)`"]}], "does not say"),
        ("a case with no place", page, good + [{**case, "id": "three", "place": "c"}], "no place on the page"),
        ("a place with no case", page, [case], "has no case"),
        ("a case the page does not say", page, [{**case, "quotes": ["`h(z)`"]}, other], "does not say"),
        ("advice with no comment", page + "\nUntil then, write it out.\n", good, "has no comment"),
        ("a printed statement nothing runs", page.replace("instead.", "instead of `q = 1`."), good, "no case runs or quotes"),
        ("a kind the runner lacks", page, [{**case, "kind": "z"}, other], "no kind"),
        ("two cases of one name", page, [case, {**other, "id": "one"}], "two cases"),
        ("a line the file does not list", page, [{**case, "lines": ["9.9"]}, other], "does not list"),
        ("a rewrite that claims nothing", page, [{**case, "rewrite": "f(x)"}, other], "claims nothing"),
        ("advice in other words", page + "\nIf you need this, refuse it yourself.\n", good, "has no comment"),
        ("an empty case file", "## T\n", [], "holds no case"),
    )
    wrong = 0
    for name, text, cases, want in plants:
        others = {"guide": guide} if any("page" in c for c in cases) else None
        faults = check(text, {"cases": cases}, {"k"}, others)
        ok = not faults if want is None else any(want in f for f in faults)
        if not ok:
            wrong += 1
            print(f"selftest: {name}: got {faults}")
    with tempfile.TemporaryDirectory() as tmp:
        deep = Path(tmp) / "docs" / "deep"
        deep.mkdir(parents=True)
        (deep / "marked.md").write_text(guide, encoding="utf-8")
        (deep / "plain.md").write_text("Write it out instead.\n", encoding="utf-8")
        found = [Path(p).name for p in marked_pages(Path(tmp))]
    if found != ["marked.md"]:
        wrong += 1
        print(f"selftest: a marked page no case names: found {found}")
    print(f"selftest: {len(plants) + 1} plants, {wrong} wrong")
    return 1 if wrong else 0


def main(argv):
    if argv == ["--selftest"]:
        return selftest()
    if argv:
        print(__doc__)
        return 2
    doc = json.loads(CASES.read_text(encoding="utf-8"))
    named = {c.get("page", HOME) for c in doc.get("cases", [])} - {HOME}
    named |= marked_pages(ROOT) - {HOME}
    others = {n: (ROOT / n).read_text(encoding="utf-8") for n in sorted(named) if (ROOT / n).is_file()}
    faults = check((ROOT / HOME).read_text(encoding="utf-8"), doc, kinds(), others)
    for fault in faults:
        print(f"FAIL: {fault}")
    print(f"check-workarounds: {len(doc.get('cases', []))} cases, {len(faults)} faults")
    return 1 if faults else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
