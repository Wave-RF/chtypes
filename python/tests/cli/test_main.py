"""The CLI over the v1 fetch contract: `python -m chtypes` / the `chtypes` script.

Driven in-process through `main(argv)` against a hand-written `file://` tree,
with the fetch layer's own environment (`CHTYPES_ARTIFACTS_URL`,
`CHTYPES_CACHE`, `CHTYPES_TRUSTED_KEYS`) rather than any test hook.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from _seams_sentinel import SHIPPED_ACTIVE
from chtypes import __main__ as cli
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _errors as fetch_errors
from chtypes.errors import ArtifactIncompatibleError
from ocifetch._registry_support import build_tree


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tree = build_tree(tmp_path / "registry")
    (tree.root / "tags").mkdir()
    # a version tag, a decorated one, and a referrers fallback tag: only the first is a version
    tags = {"name": "chtypes/v1", "tags": ["26.8", "26.8.15.10", "v26.8", f"sha256-{'0' * 64}"]}
    (tree.root / "tags" / "list").write_text(json.dumps(tags))
    monkeypatch.setenv("CHTYPES_ARTIFACTS_URL", tree.base_url)
    monkeypatch.setenv("CHTYPES_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("CHTYPES_TRUSTED_KEYS", tree.public_key.hex())
    monkeypatch.delenv("CHTYPES_ALLOW_UNSIGNED", raising=False)
    monkeypatch.setattr("chtypes._ocifetch._ensure.detect_host_platform", lambda: "linux-arm64")
    monkeypatch.chdir(tmp_path)
    return tree


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_fetch_prints_the_library_path_and_where_names_the_cache(env, tmp_path, capsys) -> None:
    code, out, err = run(capsys, "fetch", "26.8")
    assert code == 0, err
    path = Path(out.strip())
    assert (path / "libchtypes.so").read_bytes() == env.library_bytes
    assert str(path).startswith(str(tmp_path / "cache"))
    code, out, _ = run(capsys, "where")
    assert (code, out.strip()) == (0, str(tmp_path / "cache"))


def test_verify_passes_then_fails_when_the_library_changes(env, capsys) -> None:
    run(capsys, "fetch", "26.8")
    code, out, err = run(capsys, "verify")
    assert (code, out, err) == (0, "", "")
    library = Path(run(capsys, "fetch", "--offline", "26.8")[1].strip()) / "libchtypes.so"
    library.write_bytes(b"tampered")
    code, out, err = run(capsys, "verify")
    assert code == C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_CORRUPT"] and "FAILED" in err and out == ""


def test_list_shows_installed_and_only_the_published_lines(env, capsys) -> None:
    code, out, _ = run(capsys, "list")
    assert code == 0 and "installed" not in out
    assert "published 26.8 support unknown\n" in out
    assert "published 26.8.15.10" not in out and "26.8.15" not in out
    assert "v26.8" not in out and "sha256-" not in out
    run(capsys, "fetch", "26.8")
    _, out, _ = run(capsys, "list", "--offline")
    assert out.startswith("installed 26.8.15.10 linux-arm64 ") and "published" not in out
    assert out.count("\n") == 1


def test_fetch_all_takes_every_published_line(env, capsys) -> None:
    code, out, err = run(capsys, "fetch", "--all")
    assert code == 0, err
    assert len(out.strip().splitlines()) == 1  # one line published (26.8), host platform


def test_lock_then_frozen_then_offline(env, tmp_path, capsys) -> None:
    code, _, err = run(capsys, "fetch", "26.8", "--lock", "chtypes.lock")
    assert code == 0, err
    assert json.loads((tmp_path / "chtypes.lock").read_text())["schema"] == C.LOCK_SCHEMA
    code, out, err = run(capsys, "fetch", "26.8", "--frozen")  # default lock file name
    assert code == 0, err
    code, out, err = run(capsys, "fetch", "--frozen", "--all")
    assert code == 0 and len(out.strip().splitlines()) == 1, err
    code, _, err = run(capsys, "fetch", "--offline", "26.8")
    assert code == 0, err


def test_update_needs_a_lock_and_refuses_frozen(env, tmp_path, capsys) -> None:
    assert run(capsys, "fetch", "26.8", "--update")[0] == 2
    assert run(capsys, "fetch", "26.8", "--update", "--lock", "l", "--frozen")[0] == 2
    assert run(capsys, "fetch", "26.8", "--update", "--lock", "l", "--offline")[0] == 2
    run(capsys, "fetch", "26.8", "--lock", "chtypes.lock")
    code, out, err = run(capsys, "fetch", "--update", "--lock", "chtypes.lock")
    assert code == 0 and len(out.strip().splitlines()) == 1, err


def test_cache_platform_and_version_flags(env, tmp_path, capsys) -> None:
    other = tmp_path / "other"
    code, out, _ = run(capsys, "where", "--cache", str(other))
    assert (code, out.strip()) == (0, str(other))
    code, out, err = run(
        capsys, "fetch", "26.8", "--cache", str(other), "--platform", "linux-arm64"
    )
    assert code == 0 and out.startswith(str(other)), err
    assert run(capsys, "fetch", "26.8", "--platform", "plan9-x")[0] == 2
    assert run(capsys, "verify", "--cache", str(other))[0] == 0
    code, out, _ = run(capsys, "--version")
    assert code == 0 and re.fullmatch(r"chtypes \S+\n", out) and "+unknown" not in out
    for command in ("verify", "list", "where"):
        assert run(capsys, command, "--platform", "linux-arm64")[0] == 2


def test_help_is_stdout_exit_zero(env, capsys) -> None:
    for argv in (("--help",), ("-h",), ("fetch", "--help"), ("list", "-h")):
        code, out, err = run(capsys, *argv)
        assert code == 0 and "usage:" in out and err == "", argv


def test_frozen_without_a_pin_is_artifact_pinned(env, capsys) -> None:
    code, _, err = run(capsys, "fetch", "26.8", "--frozen")
    assert code == C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_PINNED"] or "lock" in err
    assert code != 0


def test_offline_miss_is_artifact_missing(env, capsys) -> None:
    code, _, err = run(capsys, "fetch", "--offline", "26.8")
    assert code == C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_MISSING"]
    assert "CHTYPES_ARTIFACT_MISSING" in err


def test_untrusted_key_exits_with_the_table_status(env, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CHTYPES_TRUSTED_KEYS", "11" * 32)
    code, _, err = run(capsys, "fetch", "26.8")
    assert code == C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_UNTRUSTED"]
    assert "CHTYPES_ARTIFACT_UNTRUSTED" in err


def test_unpublished_line_exits_with_its_status(env, capsys) -> None:
    code, _, err = run(capsys, "fetch", "25.1")
    assert code == C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_UNPUBLISHED"]


@pytest.mark.parametrize("argv", [["fetch"], ["fetch", "v26.8"], ["fetch", "--all", "26.8"], []])
def test_usage_errors_exit_2(env, capsys, argv) -> None:
    code, _, _ = run(capsys, *argv)
    assert code == 2


@pytest.mark.parametrize("code_name", sorted(C.ERROR_EXIT_CODES))
def test_every_code_in_the_table_maps_to_its_status(code_name, monkeypatch, capsys) -> None:
    """The exit status of each error code is the table's, never a number held here."""
    if code_name == "CHTYPES_ARTIFACT_INCOMPATIBLE":
        error: Exception = ArtifactIncompatibleError("boom", reason="x")
    elif code_name == "CHTYPES_CACHE_UNUSABLE":
        error = fetch_errors.CacheUnusableError("boom", path="/x", reason="unwritable")
    else:
        cls = {c.code: c for c in vars(fetch_errors).values() if _is_error(c)}[code_name]
        error = cls("boom")

    def raiser(_args):
        raise error

    monkeypatch.setitem(cli._COMMANDS, "where", raiser)
    code, _, err = run(capsys, "where")
    assert code == C.ERROR_EXIT_CODES[code_name]
    assert code_name in err


def _is_error(obj) -> bool:
    return (
        isinstance(obj, type)
        and issubclass(obj, fetch_errors.FetchError)
        and obj is not fetch_errors.FetchError
    )


def test_python_dash_m_runs_the_same_cli(tmp_path) -> None:
    # A child process: no test seam reaches it, so it speaks this version's own
    # channel, which reads an explicit cache through its subroot (rule r5).
    result = subprocess.run(
        [sys.executable, "-m", "chtypes", "where"],
        capture_output=True,
        text=True,
        env={"CHTYPES_CACHE": str(tmp_path / "c"), "PATH": ""},
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / "c" / SHIPPED_ACTIVE().root_leaf)


def _zero_x_registry(root: Path) -> None:
    for rel, body in {"26.1/manifest.json": "{}", "26.1/libchtypes.so": "0.x"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)


def test_verify_of_nothing_says_so(env, tmp_path, capsys) -> None:
    """A verify that verified nothing says so on stderr, so an empty pass never
    looks like a good one, and a 0.x registry used as the cache is named
    (public issue #486)."""
    code, out, err = run(capsys, "verify")
    assert (code, out) == (0, "")
    assert f"chtypes: verified 0 builds under {tmp_path / 'cache'}\n" in err
    zero_x = tmp_path / "zero-x"
    _zero_x_registry(zero_x)
    hint = f"{zero_x} holds a 0.x registry (26.1/manifest.json); chtypes 1.x uses an OCI layout at "
    code, _, err = run(capsys, "verify", "--cache", str(zero_x))
    assert code == 0 and f"verified 0 builds under {zero_x}" in err and hint in err
    code, _, err = run(capsys, "fetch", "--offline", "26.1", "--cache", str(zero_x))
    assert code == C.ERROR_EXIT_CODES["CHTYPES_ARTIFACT_MISSING"] and hint in err
    assert not (zero_x / "oci-layout").exists()


def test_strict_flag(env, tmp_path, monkeypatch, capsys) -> None:
    """--strict (or CHTYPES_CACHE_STRICT=1) turns every command's cache fault
    into CHTYPES_CACHE_UNUSABLE (exit 9) naming the path and the reason, and a
    verify of nothing into CHTYPES_ARTIFACT_MISSING (exit 1); the default mode
    lists nothing, exits 0 and warns (public issue #486)."""
    empty = tmp_path / "empty"
    empty.mkdir()
    code, _, err = run(capsys, "verify", "--strict", "--cache", str(empty))
    assert code == 1 and "CHTYPES_ARTIFACT_MISSING" in err
    monkeypatch.setenv("CHTYPES_CACHE_STRICT", "1")
    assert run(capsys, "verify", "--cache", str(empty))[0] == 1
    monkeypatch.delenv("CHTYPES_CACHE_STRICT")
    code, out, _ = run(capsys, "where", "--strict", "--cache", str(empty))
    assert (code, out.strip()) == (0, str(empty))
    zero_x = tmp_path / "zero-x"
    _zero_x_registry(zero_x)
    want = f"{zero_x} is unusable as a cache: layout_0x"
    for argv in (
        ["where", "--strict"],
        ["list", "--offline", "--strict"],
        ["verify", "--strict"],
        ["fetch", "--offline", "26.1", "--strict"],
    ):
        code, out, err = run(capsys, *argv, "--cache", str(zero_x))
        assert (code, out) == (9, ""), (argv, err)
        assert want in err and "CHTYPES_CACHE_UNUSABLE" in err, (argv, err)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("running as root, which a mode cannot deny")
    locked = tmp_path / "locked"
    (locked / "unpacked" / "sha256").mkdir(parents=True)
    os.chmod(locked, 0)
    try:
        with pytest.raises(PermissionError):
            os.listdir(locked)
        code, out, err = run(capsys, "list", "--offline", "--cache", str(locked))
        assert (code, out) == (0, "")
        assert (
            f"{locked} could not be read (EACCES); treated as not installed. "
            "Set CHTYPES_CACHE_STRICT=1 to make this an error." in err
        )
        code, _, err = run(capsys, "list", "--offline", "--strict", "--cache", str(locked))
        assert code == 9 and f"{locked} is unusable as a cache: unreadable_root (EACCES)" in err
    finally:
        os.chmod(locked, 0o755)


def test_a_retired_repository_exits_10_with_the_registry_message(tmp_path, monkeypatch, capsys):
    """fetch-v1.md section 2, public issue #571: every route of a retired
    repository answers 410 with the registry's document, so fetch and list
    print the registry's own message and exit 10, after one request each."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    message = "chtypes/v1 is retired: use chtypes/v2 (this registry no longer serves chtypes/v1)"
    body = json.dumps({"errors": [{"code": "DENIED", "message": message}]}).encode()
    requests: list[str] = []

    class Gone(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            requests.append(self.path)
            self.send_response(410)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = HTTPServer(("127.0.0.1", 0), Gone)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        host, port = httpd.server_address[:2]
        monkeypatch.setenv("CHTYPES_ARTIFACTS_URL", f"http://{host}:{port}/chtypes/v1")
        monkeypatch.setenv("CHTYPES_CACHE", str(tmp_path / "cache"))
        monkeypatch.setattr("chtypes._ocifetch._ensure.detect_host_platform", lambda: "linux-arm64")
        for argv in (("fetch", "26.9"), ("list",)):
            requests.clear()
            code, out, err = run(capsys, *argv)
            assert code == C.ERROR_EXIT_CODES["CHTYPES_SOURCE_RETIRED"] == 10, (argv, err)
            assert out == "" and "CHTYPES_SOURCE_RETIRED" in err and message in err, (argv, err)
            assert len(requests) == 1, (argv, requests)
    finally:
        httpd.shutdown()


@pytest.mark.parametrize("encoding", ["utf-8:strict", "ascii:strict"])
def test_a_directory_alone_on_its_line_is_its_own_bytes(tmp_path, encoding) -> None:
    """A byte that is not valid UTF-8 prints as it is, whatever the encoding of
    the output; a line feed beside it is escaped."""
    root = os.fsencode(tmp_path)
    done = subprocess.run(
        [sys.executable, "-m", "chtypes", "where", "--cache", root + b"/a\xff\xc3\xa9\nb"],
        env={**os.environ, "PYTHONIOENCODING": encoding},
        capture_output=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith(root + b"/a\xff\xc3\xa9\\u{a}b"), done.stdout
    assert done.stdout.endswith(b"\n") and done.stdout.count(b"\n") == 1, done.stdout


def test_a_directory_prints_on_a_stream_that_takes_only_text(env, tmp_path) -> None:
    with contextlib.redirect_stdout(io.StringIO()) as out:
        code = cli.main(["where", "--cache", f"{tmp_path}/a\nb"])
    assert (code, out.getvalue()) == (0, f"{tmp_path}/a\\u{{a}}b\n")


def test_printed_text_holds_no_control_character(env, tmp_path, monkeypatch, capsys) -> None:
    """Text from outside prints with its control characters escaped, the same in
    all four CLIs; a directory that a script reads is always on one line."""
    fixture = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "cli"
    if not fixture.exists() and os.environ.get("CHTYPES_REQUIRE_FIXTURES") != "1":
        pytest.skip(f"the shared cases are not in this tree ({fixture})")
    data = json.loads((fixture / "printed-text.json").read_text(encoding="utf-8"))
    assert data["schema"] == "chtypes.cli.printed-text/1" and len(data["cases"]) >= 8
    for case in data["cases"]:
        given, want = f"{tmp_path}/{case['text']}", f"{tmp_path}/{case['printed']}"
        code, _, err = run(capsys, "verify", "--cache", given)
        assert code == 0 and f"verified 0 builds under {want}\n" in err, (case["id"], err)
        code, _, err = run(capsys, "verify", "--strict", "--cache", given)
        assert code == 1 and f"no build is installed under {want}" in err, (case["id"], err)
        code, out, _ = run(capsys, "where", "--cache", given)
        assert (code, out) == (0, f"{tmp_path}/{case['one_line']}\n"), case["id"]
        line = cli._json_line([case["text"]])
        assert not re.search("[\x00-\x1f\x7f-\x9f]", line), case["id"]
        assert json.loads(line) == [case["text"]], case["id"]
    # With a build installed: fetch prints its directory, list and prune a row.
    fetch_v1 = fixture.parent / "fetch-v1"
    key = (fetch_v1 / "test-key" / "public.hex").read_text().strip()
    monkeypatch.setenv("CHTYPES_ARTIFACTS_URL", (fetch_v1 / "trees/basic/v2/chtypes/v1").as_uri())
    monkeypatch.setenv("CHTYPES_TRUSTED_KEYS", key)
    installing = {"escape-sequence", "line-feed-and-tab", "line-and-paragraph-separator"}
    chosen = [case for case in data["cases"] if case["id"] in installing]
    assert len(chosen) == len(installing)
    for case in chosen:
        given, want = f"{tmp_path}/{case['text']}", f"{tmp_path}/{case['one_line']}"
        rows = []
        for spelling in ("26.7.10.3", "26.7"):
            code, out, err = run(capsys, "fetch", spelling, "--cache", given)
            assert code == 0 and out.startswith(f"{want}/") and out.count("\n") == 1, (out, err)
            assert Path(given + out.removeprefix(want).rstrip("\n")).is_dir(), case["id"]
            rows.append(out)
        code, out, err = run(capsys, "list", "--offline", "--cache", given)
        assert code == 0 and out.count("\n") == 2, (out, err)
        assert all(f" {row}" in out for row in rows), (out, rows)
        code, out, err = run(capsys, "prune", "--dry-run", "--cache", given)
        assert (code, out) == (0, f"would-prune 26.7.10.3 linux-arm64 {rows[0]}"), err
    # How a str holds the byte 0xff, and half a surrogate pair.
    assert cli.printed("a\udcff\x1b\\\ud800") == "a\\xff\\u{1b}\\\\u{d800}"
