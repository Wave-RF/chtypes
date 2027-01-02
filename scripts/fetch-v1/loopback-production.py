#!/usr/bin/env python3
r"""scripts/fetch-v1/loopback-production.py: the four command lines on the
production generation-2 channel, against a signed build on loopback.

    scripts/fetch-v1/loopback-production.py [go] [python] [ts] [rust] [--keep <dir>]
        builds the named bindings' command lines (all four when none is named)
        and runs each through CHECKS below. Exit 0 only when every check of
        every named binding passed.
    scripts/fetch-v1/loopback-production.py --cli <name>=<command> ...
        the same checks on a command that already speaks that channel.
    scripts/fetch-v1/loopback-production.py --selftest
        proves each check with a command line that follows the contract, and
        with one planted fault at a time. No toolchain, no network.

WHAT IT SERVES. scripts/fetch-v1/server.py, over tests/fixtures/fetch-v2, on
127.0.0.1. Its build is signed with that corpus's test key, which is of the
algorithm the production channel verifies (`prod_v2.signature_algorithm` of
spec/fetch-v1/constants.json). The key is a test key: it is in no channel's
trust list and in no package, and a command trusts it here only because
`--trusted-keys` names it.

WHAT IT BUILDS. Each binding's own sources, into a test program in a scratch
directory outside the repository, with that binding's test-only channel
selector, so that it speaks the production channel in a development version too.
Nothing is written to the tree. Go and Rust compile (dependencies must be in the
module and crate caches when there is no network), Python runs through
`uv run --project python`, and TypeScript through Node's own type stripping
after `pnpm install` in ts/.

CHECKS, in this order, each in a fresh process:

  1. `where` names the production channel's own cache directory.
  2. `fetch` with no list: refused before any request, with the shared text,
     while the channel's default list is empty; CHTYPES_ARTIFACT_UNTRUSTED once
     that list names a key.
  3. `fetch` with a key of the other algorithm: a usage error, no request.
  4. `fetch` with another key of the right algorithm: CHTYPES_ARTIFACT_UNTRUSTED,
     and nothing installed.
  5. `fetch` with the test key's file: installs the build. The notice that the
     default list is replaced is printed once, and the record names the key.
  6. `resolve` and `verify` with the file: exit 0.
  7. `fetch --offline` with the file: the same directory, and no request.
  8. The same with the file on a pipe (`/dev/stdin`): the same answer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONSTANTS = json.loads((ROOT / "spec/fetch-v1/constants.json").read_text(encoding="utf-8"))
FIXTURES = ROOT / "tests/fixtures/fetch-v2"
CASE, SPELLING, PLATFORM = "line-ok", "26.8", "linux-arm64"
BINDINGS = ("go", "python", "ts", "rust")
KEY_BYTES = {"Ed25519": 32, "MLDSA65-Ed25519-SHA512": 1984}
USAGE = 2


def entry(algorithm: str, raw: bytes) -> dict[str, str]:
    return {"keyid": hashlib.sha256(raw).hexdigest()[:16], "algorithm": algorithm, "public_key_hex": raw.hex()}


def write_keys(path: Path, key: dict[str, str]) -> Path:
    path.write_text(json.dumps({"schema": 1, "keys": [key]}), encoding="utf-8")
    return path


def corpus_key(name: str) -> bytes:
    return bytes.fromhex((FIXTURES / name / "public.hex").read_text(encoding="utf-8").strip())


# ---- The test programs --------------------------------------------------------

GO_MAIN = """package main

import (
	"context"
	"os"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// Before the test runner reads its flags: this binary is the command line.
func init() {
	ocifetch.UseProdV2ForTests()
	os.Exit(run(context.Background(), os.Args[1:], os.Stdout, os.Stderr))
}
"""

PYTHON_MAIN = """import sys

sys.path.insert(0, sys.argv.pop(1))
import _fetch_seams

_fetch_seams.use_prod_v2_for_tests()
from chtypes.__main__ import main

sys.exit(main(sys.argv[1:]))
"""

# Node strips the types; the hook finds the .ts file a .js import names, and
# gives every import of src/ocifetch/active the test suite's selectors, as
# ts/vitest.config.ts does.
TS_MAIN = """import { existsSync } from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const ts = process.argv[2];
const file = (name) => pathToFileURL(path.join(ts, name)).href;
const shipped = file('src/ocifetch/active.ts');
const selectors = file('test/support/active.ts');
registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith('.') && specifier.endsWith('.js') && context.parentURL?.startsWith('file:')) {
      const url = new URL(specifier.slice(0, -3) + '.ts', context.parentURL).href;
      if (existsSync(fileURLToPath(url))) {
        const swapped = url === shipped && context.parentURL !== selectors ? selectors : url;
        return { url: swapped, format: 'module-typescript', shortCircuit: true };
      }
    }
    return next(specifier, context);
  },
});
const { useProdV2ForTests } = await import(selectors);
useProdV2ForTests();
const { runCli } = await import(file('src/cli.ts'));
process.exitCode = await runCli(process.argv.slice(3));
"""

RUST_MAIN = """macro_rules! layer_unit_tests {
    ($($tests:tt)*) => {};
}

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

#[path = "../src/cli.rs"]
mod cli;

fn main() {
    let _prod = ocifetch::channel::use_prod_v2_for_tests();
    let args: Vec<String> = std::env::args().skip(1).collect();
    std::process::exit(cli::run(&args).into());
}
"""


def build(argv: list[str], cwd: Path, **env: str) -> str:
    done = subprocess.run(argv, cwd=cwd, env={**os.environ, **env}, stdout=subprocess.PIPE, text=True, check=False)
    if done.returncode != 0:
        sys.exit(f"loopback-production: building failed ({done.returncode}): {shlex.join(argv)}")
    return done.stdout


def build_go(work: Path) -> list[str]:
    source, overlay, binary = work / "loopback_main_test.go", work / "overlay.json", work / "cli-go"
    source.write_text(GO_MAIN, encoding="utf-8")
    overlay.write_text(json.dumps({"Replace": {str(ROOT / "go/cmd/chtypes/loopback_main_test.go"): str(source)}}), encoding="utf-8")
    build(["go", "test", "-c", "-tags", "chtypes_testseams", "-overlay", str(overlay), "-o", str(binary), "./cmd/chtypes"], ROOT / "go")
    return [str(binary)]


def build_python(work: Path) -> list[str]:
    main = work / "cli_python.py"
    main.write_text(PYTHON_MAIN, encoding="utf-8")
    python = build(["uv", "run", "--project", str(ROOT / "python"), "python", "-c", "import sys; print(sys.executable)"], work).strip()
    return [python, str(main), str(ROOT / "python/tests")]


def build_ts(work: Path) -> list[str]:
    main = work / "cli-ts.mjs"
    main.write_text(TS_MAIN, encoding="utf-8")
    return ["node", "--no-warnings", "--experimental-transform-types", str(main), str(ROOT / "ts")]


def build_rust(work: Path) -> list[str]:
    # A copy, because a Cargo test target has to be in the package it tests.
    crate = work / "rust"
    shutil.copytree(ROOT / "rust", crate, ignore=shutil.ignore_patterns("target"))
    manifest = crate / "Cargo.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8") + '\n[[test]]\nname = "loopback_production"\nharness = false\n', encoding="utf-8")
    (crate / "tests" / "loopback_production.rs").write_text(RUST_MAIN, encoding="utf-8")
    out = build(["cargo", "test", "--locked", "--no-run", "--test", "loopback_production", "--message-format=json"], crate)
    for line in out.splitlines():
        message = json.loads(line)
        if message.get("executable") and message["target"]["name"] == "loopback_production":
            return [message["executable"]]
    sys.exit("loopback-production: cargo built no loopback_production program")


BUILDERS: dict[str, Callable[[Path], list[str]]] = {"go": build_go, "python": build_python, "ts": build_ts, "rust": build_rust}


# ---- The checks ---------------------------------------------------------------


class Server:
    """server.py over the generation-2 corpus, until `close`."""

    def __init__(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/fetch-v1/server.py"), "--fixtures", str(FIXTURES), "--port", "0"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        assert self.process.stdout is not None
        words = self.process.stdout.readline().split()
        if len(words) != 3 or words[0] != "LISTENING":
            self.close()
            sys.exit("loopback-production: server.py did not start")
        self.origin = f"http://127.0.0.1:{words[1]}"
        self.base = f"{self.origin}/s-{CASE}/chtypes/v1"

    def requests(self) -> int:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{self.origin}/_log/s-{CASE}", timeout=30) as answer:
            return len(json.load(answer))

    def close(self) -> None:
        self.process.terminate()
        self.process.wait()


def check(name: str, command: list[str], server: Server, work: Path, has_default: bool) -> list[str]:
    """Runs CHECKS on `command`; prints one line for each and returns the failed ones."""
    production = CONSTANTS["prod_v2"]
    algorithm = production["signature_algorithm"]
    other_algorithm = next(a for a in KEY_BYTES if a != algorithm)
    texts, untrusted = CONSTANTS["texts"], CONSTANTS["errors"]["CHTYPES_ARTIFACT_UNTRUSTED"]
    key = entry(algorithm, corpus_key("test-key"))
    keys = write_keys(work / "test-key.json", key)
    other_key = write_keys(work / "other-key.json", entry(algorithm, corpus_key("other-key")))
    # Its length and its id are right, so only its algorithm is wrong.
    other = write_keys(work / "other-algorithm.json", entry(other_algorithm, b"\x07" * KEY_BYTES[other_algorithm]))
    notice = texts["warning_trust_replaced"].format(n=1, source=texts["trust_list_file"], keyids=key["keyid"])
    cache = work / "cache"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHTYPES_") and not k.lower().endswith("_proxy")}
    env |= {"CHTYPES_ARTIFACTS_URL": server.base, "CHTYPES_CACHE": str(cache)}
    failed: list[str] = []

    def run(*args: str, stdin: str = "") -> tuple[int, str, str, int]:
        before = server.requests()
        done = subprocess.run([*command, *args], env=env, cwd=work, input=stdin, capture_output=True, text=True, timeout=300, check=False)
        return done.returncode, done.stdout, done.stderr, server.requests() - before

    def expect(what: str, answer: tuple[int, str, str, int], problems: dict[str, bool]) -> None:
        wrong = [problem for problem, there in problems.items() if there]
        if wrong:
            failed.append(what)
            code, out, err, requests = answer
            print(f"FAIL {name}: {what}: {'; '.join(wrong)}\n  exit {code}, {requests} requests\n  stdout: {out.strip()[:800]}\n  stderr: {err.strip()[:800]}")
        else:
            print(f"ok   {name}: {what}")

    def installed() -> list[Path]:
        return sorted(cache.rglob("verified.json"))

    fetch = ("fetch", SPELLING, "--platform", PLATFORM)

    a = run("where")
    root = cache / production["cache_leaf"]
    expect("where names the production cache", a, {"not exit 0": a[0] != 0, f"not {root}": str(root) not in a[1].split(), "a request": a[3] != 0})

    a = run(*fetch)
    if has_default:
        expect("no list: the default keys do not trust it", a, {f"not exit {untrusted}": a[0] != untrusted, "installed": bool(installed())})
    else:
        expect("no list: refused before a request", a, {f"not exit {USAGE}": a[0] != USAGE, "a request": a[3] != 0, "not the shared text": texts["trust_no_default"] not in a[2], "installed": bool(installed())})

    a = run(*fetch, "--trusted-keys", str(other))
    text = texts["trust_wrong_algorithm"].format(where=texts["trust_list_file"], n=1, got=other_algorithm, want=algorithm)
    expect("a key of the other algorithm: refused before a request", a, {f"not exit {USAGE}": a[0] != USAGE, "a request": a[3] != 0, "not the shared text": text not in a[2], "installed": bool(installed())})

    a = run(*fetch, "--trusted-keys", str(other_key))
    expect("another key: not trusted", a, {f"not exit {untrusted}": a[0] != untrusted, "no request": a[3] == 0, "not the code": "CHTYPES_ARTIFACT_UNTRUSTED" not in a[2], "installed": bool(installed())})

    a = run(*fetch, "--trusted-keys", str(keys))
    directory = a[1].strip()
    records = [json.loads(p.read_text(encoding="utf-8")) for p in installed()]
    signers = [r.get("signed_by") for r in records]
    expect("the test key's file: installed", a, {"not exit 0": a[0] != 0, "no request": a[3] == 0, "not one notice": a[2].count(notice) != 1, f"signers {signers}, not [{key['keyid']}]": signers != [key["keyid"]], "stdout is not the installed directory": not directory or not (Path(directory) / "verified.json").is_file()})

    for args in (("resolve", SPELLING), ("verify",)):
        a = run(*args, "--trusted-keys", str(keys))
        expect(f"{args[0]} with the file", a, {"not exit 0": a[0] != 0, "not one notice": a[2].count(notice) != 1})

    for what, file, piped in (("fetch --offline with the file", str(keys), ""), ("the file on a pipe", "/dev/stdin", keys.read_text(encoding="utf-8"))):
        a = run(*fetch, "--offline", "--trusted-keys", file, stdin=piped)
        expect(what, a, {"not exit 0": a[0] != 0, "a request": a[3] != 0, "not one notice": a[2].count(notice) != 1, "not the same directory": a[1].strip() != directory or not directory})
    return failed


# ---- The selftest -------------------------------------------------------------

# A command line that follows the contract as far as the checks look, without a
# signature check of its own: it takes the test key's id as the build's signer.
FAKE = r"""
import hashlib, json, os, pathlib, sys, urllib.request
fault, constants, signer = sys.argv[1], json.load(open(sys.argv[2])), sys.argv[3]
args = sys.argv[4:]
P, T = constants["prod_v2"], constants["texts"]
root = pathlib.Path(os.environ["CHTYPES_CACHE"], "v2-dev" if fault == "dev-root" else P["cache_leaf"])
entry = root / "unpacked" / "one"
def get():
    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(urllib.request.Request(
        os.environ["CHTYPES_ARTIFACTS_URL"].replace("/s-", "/v2/s-", 1) + "/manifests/26.8", headers={"User-Agent": "chtypes-go/2.0.0"})).read()
def stop(code, text):
    sys.stderr.write(text + "\n"); sys.exit(code)
def install():
    entry.mkdir(parents=True, exist_ok=True)
    (entry / "verified.json").write_text(json.dumps({"signed_by": "0" * 16 if fault == "record-names-another" else signer}))
if args[0] == "where":
    print(root); sys.exit(0)
if fault == "early-request": get()
if "--trusted-keys" not in args or fault == "file-ignored":
    if fault == "no-list-fetches": get(); install()
    stop(2, "chtypes: no key" if fault == "own-text" else T["trust_no_default"])
path = args[args.index("--trusted-keys") + 1]
if fault == "no-pipe" and not os.path.isfile(path): stop(2, T["trust_file_unreadable"].format(where=T["trust_list_file"]))
key = json.load(open(path))["keys"][0]
if key["algorithm"] != P["signature_algorithm"] and fault != "any-algorithm":
    stop(2, T["trust_wrong_algorithm"].format(where=T["trust_list_file"], n=1, got=key["algorithm"], want=P["signature_algorithm"]))
notice = T["warning_trust_replaced"].format(n=1, source=T["trust_list_file"], keyids=key["keyid"])
for _ in range({"no-notice": 0, "notice-twice": 2}.get(fault, 1)): sys.stderr.write(notice + "\n")
if args[0] != "fetch": sys.exit(1 if fault == args[0] + "-fails" else 0)
if "--offline" not in args or fault == "offline-asks": get()
if key["keyid"] != signer and fault != "any-key":
    if fault == "installs-first": install()
    stop(constants["errors"]["CHTYPES_ARTIFACT_UNTRUSTED"], "chtypes: CHTYPES_ARTIFACT_UNTRUSTED")
install(); print(entry)
"""

# Each planted fault, and the check that has to fail for it.
FAULTS = {
    "dev-root": "where names the production cache",
    "no-list-fetches": "no list: refused before a request",
    "own-text": "no list: refused before a request",
    "early-request": "no list: refused before a request",
    "any-algorithm": "a key of the other algorithm: refused before a request",
    "any-key": "another key: not trusted",
    "installs-first": "another key: not trusted",
    "file-ignored": "the test key's file: installed",
    "record-names-another": "the test key's file: installed",
    "no-notice": "the test key's file: installed",
    "notice-twice": "the test key's file: installed",
    "resolve-fails": "resolve with the file",
    "verify-fails": "verify with the file",
    "offline-asks": "fetch --offline with the file",
    "no-pipe": "the file on a pipe",
}


def selftest(work: Path) -> int:
    fake = work / "fake.py"
    fake.write_text(FAKE, encoding="utf-8")
    signer = entry("", corpus_key("test-key"))["keyid"]
    server = Server()
    bad = 0
    try:
        for fault in ("none", *FAULTS):
            run_dir = work / fault
            run_dir.mkdir()
            command = [sys.executable, str(fake), fault, str(ROOT / "spec/fetch-v1/constants.json"), signer]
            failed = check(f"fake ({fault})", command, server, run_dir, has_default=False)
            right = not failed if fault == "none" else FAULTS[fault] in failed
            bad += not right
            print(f"selftest {'ok' if right else 'FAIL'}: {fault}: {failed or 'every check passed'}")
    finally:
        server.close()
    print(f"selftest: {len(FAULTS)} planted faults, {bad} wrong")
    return 1 if bad else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binding", nargs="*", help="go, python, ts, rust (default: all four)")
    parser.add_argument("--cli", action="append", default=[], metavar="NAME=COMMAND")
    parser.add_argument("--keep", type=Path, metavar="DIR", help="build and run in this new directory and keep it")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if unknown := [b for b in args.binding if b not in BINDINGS]:
        parser.error(f"unknown binding {', '.join(unknown)}")
    given = [c.partition("=") for c in args.cli]
    if any(not name or not command for name, _, command in given):
        parser.error("--cli takes <name>=<command>")
    if args.keep:
        args.keep.mkdir(parents=True)
    work = args.keep.resolve() if args.keep else Path(tempfile.mkdtemp(prefix="loopback-")).resolve()
    try:
        if args.selftest:
            return selftest(work)
        commands = {name: shlex.split(command) for name, _, command in given}
        for binding in args.binding or ([] if given else BINDINGS):
            (work / f"build-{binding}").mkdir()
            commands[binding] = BUILDERS[binding](work / f"build-{binding}")
        failures = 0
        server = Server()
        try:
            for name, command in commands.items():
                (work / f"run-{name}").mkdir()
                failures += len(check(name, command, server, work / f"run-{name}", has_default=bool(CONSTANTS["prod_v2"]["keys"])))
        finally:
            server.close()
        print(f"loopback-production: {', '.join(commands)}: {f'{failures} checks failed' if failures else 'every check passed'}")
        return 1 if failures else 0
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
