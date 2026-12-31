"""``python -m chtypes`` and the ``chtypes`` console script, over the v1 fetch layer
(docs/guides/fetch-v1.md).

    chtypes fetch <spelling>... | --all  [--platform <os-arch>] [--cache <dir>] [--lock <file>]
                                         [--frozen] [--offline] [--update] [--strict]
                                         [--allow-revoked] [--require-revocation-check]
                                         [--allow-unsigned] [--trusted-keys <file>]
    chtypes verify [--cache <dir>] [--strict] [--trusted-keys <file>]
                   re-verify every installed build
    chtypes list   [--cache <dir>] [--offline] [--strict]
    chtypes where  [--cache <dir>] [--strict] [--all]   the cache root; --all: every search dir
    chtypes resolve <spelling> [--json] [--cache <dir>] [--offline] [--strict] [--allow-unsigned]
                               [--trusted-keys <file>]
                   the build and manifest each platform resolves to, verified; installs nothing
    chtypes prune  [--line <line>] [--keep <n>] [--dry-run] [--cache <dir>] [--strict]
                   remove the builds of each line newer ones supersede, keeping the newest n

A spelling is `26.8`, `26.8.15` or `26.8.15.10`. Exit statuses come from the
`errors` table of spec/fetch-v1/constants.json (generated into the fetch layer
as `ERROR_EXIT_CODES`); a usage error exits 2 and success exits 0. Progress and
diagnostics go to stderr; `fetch` prints one installed library path per line on
stdout.

The version says which channel the command speaks, and the last paragraph of
`chtypes --help` says what that means. A development version, 2.0.0.devN, is
UNSTABLE, staging only, not for production: it speaks the ABI v2 dev channel
(spec/abi-v2/docs.md, rules r5 and r6), so it fetches only from
https://registry-staging.wavehouse.dev/chtypes/v2-dev and trusts only the
staging key; every option and variable that names another registry or another
key, or that allows an unsigned artifact, is ignored with one warning; --lock,
--frozen and --update are refused before any network call; and its cache is
v2-dev, under an explicit cache or ${XDG_CACHE_HOME:-~/.cache}/chtypes. A
released version speaks the production channel, which has overrides and pins, and
its cache is v2 (docs/guides/fetch-v1.md, "Generation 2 after the lock").
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import replace

from . import __version__ as chtypes_version
from . import _ocifetch as fetch_layer
from ._codes import CODE_ARTIFACT_CORRUPT, CODE_ARTIFACT_REVOKED
from ._ocifetch import _channel
from ._ocifetch import _constants as C
from ._ocifetch._ensure import (
    missing_notes,
    typed_failures,
    with_notes,
)
from ._ocifetch._entrypolicy import EntryNotUsedError
from ._ocifetch._errors import ArtifactCorruptError, ArtifactMissingError, FetchError
from ._ocifetch._faults import probe_roots
from ._ocifetch._help import help_notice
from ._ocifetch._http import fetch_from_bases, json_object
from ._ocifetch._layout import resolve_cache_root, search_roots
from ._ocifetch._lock import load_lock
from ._ocifetch._prune import is_line, line_of
from ._ocifetch._trust import trusted_keys_from_file
from ._printed import one_line, printed
from .errors import ChtypesError, UsageError
from .registry import FetchOptions

__all__ = ["main"]

EXIT_OK = 0
EXIT_USAGE = 2
# A failure that carries no code from the table (a lock file that cannot be
# read, an interrupted run): the status the table gives its verification codes.
_EXIT_FALLBACK = C.ERROR_EXIT_CODES[CODE_ARTIFACT_CORRUPT]
_EXIT_INTERRUPTED = 130


def _say(line: str) -> None:
    sys.stderr.write(printed(line) + "\n")
    sys.stderr.flush()


def _say_warning(text: str) -> None:
    """One line with one prefix: the fetch layer's own warnings begin `chtypes: `,
    some with `WARNING: ` after it, for a program that prints them as they are."""
    text = text.removeprefix("chtypes: ").removeprefix("WARNING: ")
    _say(f"chtypes: warning: {text}")


def _print(line: str) -> None:
    sys.stdout.write(printed(line) + "\n")


def _print_dir(directory: object) -> None:
    """A directory alone on its line, for a script to read: its own bytes,
    whatever the encoding of the output. A stream that takes only text, such as
    `io.StringIO`, gets the text."""
    line = one_line(directory) + "\n"
    binary = getattr(sys.stdout, "buffer", None)
    if binary is None:
        sys.stdout.write(line)
        return
    sys.stdout.flush()
    binary.write(os.fsencode(line))
    binary.flush()


def _json_line(doc: object) -> str:
    """One line of JSON. json.dumps writes U+007F as it is, so it is escaped here."""
    return json.dumps(doc, separators=(",", ":")).replace("\x7f", "\\u007f")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        _say(f"chtypes: {message}")
        raise SystemExit(EXIT_USAGE)


def _display_version() -> str:
    """The package version; an uninstalled or dev build is 0.0.0-dev."""
    if chtypes_version.startswith("0.0.0+"):
        return "0.0.0-dev"
    return chtypes_version


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="chtypes",
        description="Fetch, verify and locate chtypes artifacts (docs/guides/fetch-v1.md).",
        epilog=help_notice(),
        # The notice keeps its own line breaks, whatever the terminal's width.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"chtypes {_display_version()}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    def allow_unsigned_option(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--allow-unsigned",
            action="store_true",
            help="use a build no trusted signature covers, with one warning "
            "(this call only; never a lock's pin)",
        )

    def trusted_keys_option(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--trusted-keys",
            metavar="<file>",
            help="trust the public keys this JSON file lists, and no other "
            "(docs/guides/fetch-v1.md section 4)",
        )

    def cache_option(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--cache", metavar="<dir>", help="the cache directory (default: CHTYPES_CACHE)"
        )
        p.add_argument(
            "--strict",
            action="store_true",
            help="a cache that cannot be read is CHTYPES_CACHE_UNUSABLE, never not-installed "
            "(default: CHTYPES_CACHE_STRICT=1)",
        )

    fetch = sub.add_parser(
        "fetch",
        help="install one or more versions, verified",
        description="Resolve, verify and install versions (docs/guides/fetch-v1.md sections 3-6).",
    )
    fetch.add_argument(
        "spellings",
        nargs="*",
        metavar="<spelling>",
        help="26.8, 26.8.15 or 26.8.15.10 (no v prefix, no channel suffix)",
    )
    fetch.add_argument(
        "--all",
        action="store_true",
        help="every line the registry publishes (with --frozen: every request the lock pins; "
        "with --offline: every line installed for the platform)",
    )
    fetch.add_argument(
        "--platform", metavar="<os-arch>", help="one of the platform keys (default: this host)"
    )
    cache_option(fetch)
    fetch.add_argument(
        "--update",
        action="store_true",
        help="re-resolve every locked request and rewrite the lock (requires --lock)",
    )
    fetch.add_argument(
        "--lock",
        metavar="<file>",
        help=f"write the lock file (default name {C.LOCK_DEFAULT_FILE}); with --frozen, read it",
    )
    fetch.add_argument(
        "--frozen",
        action="store_true",
        help="fetch only what the lock pins, by digest, with no tag or referrer lookups",
    )
    fetch.add_argument(
        "--offline",
        action="store_true",
        help=(
            "never touch a source: installed and verified, or CHTYPES_ARTIFACT_MISSING "
            "(or set CHTYPES_OFFLINE=1)"
        ),
    )
    fetch.add_argument(
        "--allow-revoked",
        action="store_true",
        help=(
            "use a build a verified revocation refuses, with one warning "
            "(this call only; never --lock or --update)"
        ),
    )
    fetch.add_argument(
        "--require-revocation-check",
        action="store_true",
        help="a revocation status that cannot be read is the transport's error, not a warning",
    )
    allow_unsigned_option(fetch)
    trusted_keys_option(fetch)

    verify = sub.add_parser(
        "verify",
        help="re-verify the installed cache",
        description="Re-hash every installed library against its own verified record.",
    )
    cache_option(verify)
    trusted_keys_option(verify)

    listing = sub.add_parser(
        "list",
        help="what is installed, and what the registry publishes",
        description="What is installed, and the lines the registry publishes.",
    )
    cache_option(listing)
    listing.add_argument(
        "--offline",
        action="store_true",
        help="list only what is installed; no network (or set CHTYPES_OFFLINE=1)",
    )

    where = sub.add_parser(
        "where",
        help="the cache root",
        description="Print the cache root; with --all, every directory searched.",
    )
    cache_option(where)
    where.add_argument(
        "--all",
        action="store_true",
        help="every directory searched, in order, the cache root first (one per line)",
    )

    resolving = sub.add_parser(
        "resolve",
        help="the build and manifest each platform resolves to, verified; installs nothing",
        description=(
            "What a line or version resolves to on every platform the registry offers, "
            "each signature verified, with no layer downloaded (docs/guides/fetch-v1.md section 3)."
        ),
    )
    resolving.add_argument(
        "spelling",
        metavar="<spelling>",
        help="26.8, 26.8.15 or 26.8.15.10 (no v prefix, no channel suffix)",
    )
    resolving.add_argument(
        "--json",
        action="store_true",
        help="print one JSON array, one object per platform, instead of one line per platform",
    )
    cache_option(resolving)
    resolving.add_argument(
        "--offline",
        action="store_true",
        help="answer from the cache; no network (or set CHTYPES_OFFLINE=1)",
    )
    allow_unsigned_option(resolving)
    trusted_keys_option(resolving)

    pruning = sub.add_parser(
        "prune",
        help="remove the builds of each line newer ones supersede, keeping the newest n",
        description=(
            "Remove the installed builds of each line that newer installed builds of the same line "
            "and platform supersede, keeping the newest n, and never one a running process holds "
            "(docs/guides/fetch-v1.md section 1)."
        ),
    )
    pruning.add_argument(
        "--line", metavar="<line>", help="prune only this line, such as 26.8 (default: every line)"
    )
    pruning.add_argument(
        "--keep",
        metavar="<n>",
        type=int,
        default=1,
        help="how many of each line's newest builds to keep, per platform (at least 1; default 1)",
    )
    pruning.add_argument(
        "--dry-run", action="store_true", help="print what would be removed, and remove nothing"
    )
    cache_option(pruning)
    return parser


def _options(args: argparse.Namespace, *, platform: str | None = None):
    lock_path = None
    lock_write = False
    if getattr(args, "frozen", False):
        lock_path = args.lock or C.LOCK_DEFAULT_FILE
    elif getattr(args, "update", False):
        lock_path = args.lock
    elif getattr(args, "lock", None):
        lock_path = args.lock
        lock_write = True
    fetch = FetchOptions(
        cache_dir=getattr(args, "cache", None),
        strict_cache=True if getattr(args, "strict", False) else None,
        offline=getattr(args, "offline", False),
        frozen=getattr(args, "frozen", False),
        lock_path=lock_path,
        lock_write=lock_write,
        update=getattr(args, "update", False),
        allow_revoked=getattr(args, "allow_revoked", False),
        require_revocation_check=getattr(args, "require_revocation_check", False),
        allow_unsigned=getattr(args, "allow_unsigned", False),
    )
    options = fetch._to_options(platform)
    keys_file = getattr(args, "trusted_keys", None)
    if keys_file is None:
        return options
    channel = _channel.active()
    # A channel that ignores the option ignores the file, and does not open it.
    keys = (
        trusted_keys_from_file(keys_file, channel.signature_algorithm)
        if channel.overridable
        else ()
    )
    return replace(options, trusted_keys=keys, trust_source=C.TEXT_TRUST_LIST_FILE)


# The published lines: exactly two parts, no leading zeros (Go's `lineTag`).
_LINE_SPELLING = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def _published_tags(options) -> list[str]:
    """The registry's `tags/list`, kept to the published lines (two-part tags),
    in numeric order: three- and four-part versions, aliases, the referrers
    fallback tags (`sha256-<hex>`) and anything else a repository carries are
    dropped (docs/guides/fetch-v1.md section 3)."""
    options.check_sources()
    resp = typed_failures(
        lambda: fetch_from_bases(
            options.addresses(),
            "/tags/list",
            mode="tag",
            accept=("application/json",),
            max_bytes=C.TAGS_LIST_MAX_BYTES,
            policy=options.fetch_policy(),
            retry=options.retry,
        )
    )
    tags = json_object(resp.body, "chtypes: tags/list").get("tags") or []
    if not isinstance(tags, list):
        raise ArtifactCorruptError("chtypes: tags/list was not a tag list")
    keep = [t for t in tags if isinstance(t, str) and _LINE_SPELLING.fullmatch(t)]
    return _in_order(keep)


def _in_order(lines: Iterable[str]) -> list[str]:
    """Two-part lines, each once, in numeric order: 26.3 before 26.10."""
    return sorted(set(lines), key=lambda t: tuple(int(p) for p in t.split(".")))


def _installed_lines(options, platform: str) -> list[str]:
    """`fetch --all --offline`: the line of every build installed for `platform`,
    whoever signed it, with no request. A build of another fingerprint is not one
    of them: no lookup of this SDK sees it (`_channel.visible`)."""
    lines = _in_order(
        line_of(r.version)
        for r in fetch_layer.list_installed(options)
        if r.platform == platform and _channel.visible(r.predicate)
    )
    if not lines:
        raise ArtifactMissingError(
            with_notes(
                f"chtypes: no build is installed for {platform}; offline", missing_notes(options)
            )
        )
    return lines


def _cmd_fetch(args: argparse.Namespace) -> int:
    # A dev SDK pins nothing: the refusal comes before anything else, the
    # network above all (rule r6).
    if (args.lock or args.frozen or args.update) and not _channel.active().pinnable:
        raise ValueError(f"chtypes: {_channel.PINNING_REFUSED}")
    if args.all and args.spellings:
        raise ValueError("chtypes: give spellings or --all, not both")
    if not args.all and not args.spellings and not args.update:
        raise ValueError("chtypes: name at least one version, or pass --all")
    if args.update and not args.lock:
        raise ValueError("chtypes: --update requires --lock")
    if args.update and (args.frozen or args.offline):
        raise ValueError("chtypes: --update cannot be combined with --frozen or --offline")
    # What was asked for comes first, all of it, then the registry's addresses, and only
    # then a lock.
    asked = [fetch_layer.Request(s) for s in args.spellings]
    options = _options(args, platform=args.platform)
    platform = options.resolved_platform()
    # One command is one operation, for however many versions, and `--all` asks the
    # registry for its tags: the keys come before that.
    options = options.begin_operation()
    options.check_sources()
    if args.all:
        if args.frozen or args.update:
            lock = load_lock(options.lock_path)
            spellings = list(lock.requests)
        elif options.resolved_offline():
            spellings = _installed_lines(options, platform)
        else:
            spellings = _published_tags(options)
            if not spellings:
                _say("chtypes: the registry publishes no lines")
    elif args.update and not asked:
        spellings = list(load_lock(options.lock_path).requests)
    else:
        spellings = []
    requests = asked or [fetch_layer.Request(s) for s in spellings]
    # `--all --offline`: a line only builds this call may not use would answer is a
    # failure of that line alone; the others are still answered.
    every_line = args.all and options.resolved_offline() and not args.frozen
    not_used: EntryNotUsedError | None = None
    for request in requests:
        try:
            resolved = fetch_layer.ensure(request, options)
        except EntryNotUsedError as exc:
            if not every_line:
                raise
            _say(str(exc))
            not_used = exc
            continue
        for warning in resolved.warnings:
            _say_warning(warning)
        state = "already installed" if resolved.already_installed else "installed"
        _say(f"chtypes: {request.spelling} -> {resolved.version} ({resolved.platform}) {state}")
        _print_dir(resolved.dir)
    sys.stdout.flush()
    if not_used is not None:
        _say(f"chtypes: {not_used.code}")
        return C.ERROR_EXIT_CODES[not_used.code]
    return EXIT_OK


def _say_notes(options) -> None:
    """What the cache says about itself in the default mode: a warning per root
    or entry it could not read, and the 0.x hint."""
    for note in missing_notes(options):
        _say(f"chtypes: {note}")


def _cmd_verify(args: argparse.Namespace) -> int:
    options = _options(args)
    results = fetch_layer.verify_installed(options)
    if not results:
        # An empty pass must never look like a good one (public issue #486):
        # say that nothing was verified, and why when the cache says why. In
        # strict mode it is a failure, so a mounted cache can be health-checked.
        root = resolve_cache_root(args.cache)
        _say(f"chtypes: verified 0 builds under {root}")
        _say_notes(options)
        if options.resolved_strict():
            raise ArtifactMissingError(
                f"chtypes: no build is installed under {root}, and strict mode needs one"
            )
        return EXIT_OK
    _say_notes(options)
    failed = 0
    revoked = 0
    for r in results:
        if r.revocation is not None:
            # A build a stored revocation refuses (docs/guides/fetch-v1.md,
            # "Build-level revocation"); it is reported whatever its bytes say.
            revoked += 1
            _say(f"REVOKED {r.version} {r.platform} {r.dir}: {r.detail}")
        elif not r.ok:
            failed += 1
            _say(f"chtypes: FAILED {r.version} {r.platform} {r.dir}: {r.detail}")
    if revoked:
        # Exit 11 wins over a mismatch's 1: a revocation is the more specific finding.
        _say(
            f"chtypes: {revoked} of {len(results)} installed build(s) are revoked "
            f"[{CODE_ARTIFACT_REVOKED}]"
        )
        return C.ERROR_EXIT_CODES[CODE_ARTIFACT_REVOKED]
    if failed:
        _say(f"chtypes: {failed} of {len(results)} installed build(s) FAILED verification")
        return C.ERROR_EXIT_CODES[CODE_ARTIFACT_CORRUPT]
    return EXIT_OK


def _cmd_list(args: argparse.Namespace) -> int:
    options = _options(args)
    installed = fetch_layer.list_installed(options)
    for r in sorted(installed, key=lambda r: (r.version, r.platform)):
        _print(f"installed {r.version} {r.platform} {one_line(r.dir)}")
    sys.stdout.flush()
    _say_notes(options)
    if not options.resolved_offline():
        for tag in _published_tags(options):
            _print(f"published {tag} support unknown")
    sys.stdout.flush()
    return EXIT_OK


def _cmd_where(args: argparse.Namespace) -> int:
    options = _options(args)
    if options.resolved_strict():
        # Strict mode checks the root before naming it.
        probe_roots(search_roots(options.cache_dir, options.system_dirs), strict=True)
    if args.all:
        for directory in search_roots(options.cache_dir, options.system_dirs):
            _print_dir(directory)
        return EXIT_OK
    _print_dir(resolve_cache_root(args.cache))
    return EXIT_OK


def _cmd_resolve(args: argparse.Namespace) -> int:
    request = fetch_layer.Request(args.spelling)  # a spelling error: usage, before any I/O
    options = _options(args)
    rows, warnings = fetch_layer.resolve(request, options)
    for warning in warnings:
        _say_warning(warning)
    if args.json:
        doc = [
            {"platform": r.platform, "version": r.version, "build": r.build, "manifest": r.manifest}
            for r in rows
        ]
        _print(_json_line(doc))
    else:
        for r in rows:
            _print(f"resolved {r.version} {r.platform} {r.build} {r.manifest}")
    sys.stdout.flush()
    return EXIT_OK


def _cmd_prune(args: argparse.Namespace) -> int:
    if args.keep < 1:
        raise ValueError(f"chtypes: --keep is at least 1, not {args.keep}")
    if args.line is not None and not is_line(args.line):
        raise ValueError(f"chtypes: --line takes a two-part line such as 26.8, not {args.line!r}")
    options = _options(args)
    results = fetch_layer.prune(options, line=args.line, keep=args.keep, dry_run=args.dry_run)
    removed = 0
    for r in results:
        if r.in_use:
            word = "in-use"
        else:
            removed += 1
            word = "would-prune" if args.dry_run else "pruned"
        _print(f"{word} {r.version} {r.platform} {one_line(r.dir)}")
    sys.stdout.flush()
    _say_notes(options)
    root = resolve_cache_root(args.cache)
    _say(f"chtypes: {'would prune' if args.dry_run else 'pruned'} {removed} build(s) under {root}")
    return EXIT_OK


_COMMANDS = {
    "fetch": _cmd_fetch,
    "verify": _cmd_verify,
    "list": _cmd_list,
    "where": _cmd_where,
    "resolve": _cmd_resolve,
    "prune": _cmd_prune,
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI; returns the exit status."""
    try:
        args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:  # argparse: a usage error (2) or --help (0)
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    try:
        return _COMMANDS[args.command](args)
    except (ValueError, UsageError) as exc:  # a bad spelling, option or trust list
        _say(str(exc))
        return EXIT_USAGE
    except (FetchError, ChtypesError) as exc:
        code = getattr(exc, "code", "")
        _say(str(exc))
        if code:
            _say(f"chtypes: {code}")
        return C.ERROR_EXIT_CODES.get(code, _EXIT_FALLBACK)
    except OSError as exc:
        _say(f"chtypes: {exc}")
        return _EXIT_FALLBACK
    except KeyboardInterrupt:
        _say("chtypes: interrupted")
        return _EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
