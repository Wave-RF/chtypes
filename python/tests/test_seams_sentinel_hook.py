"""The session hook's plant: conftest.py's `pytest_sessionstart` runs the setup
sentinel (`_seams_sentinel.py`) before one test is collected.

A child pytest runs over a copy of this folder's conftest.py, the sentinel and
the support modules they import, with one probe test. Its plant is a module of
the package that binds the shipped `_channel.active` at import, loaded as a
plugin before conftest.py: the run must stop with the sentinel's text. Its
deletion mutant is the same copy with `pytest_sessionstart` deleted from
conftest.py: the run then passes, plant and all, so the hook alone turned it
red. Its control, the copy with no plant, passes too. The package and this
suite are read, never changed: the copy lives in a temporary folder.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
HOOK = "pytest_sessionstart"
SENTINEL_TEXT = "the fetch seams do not take (tests/_seams_sentinel.py); no test ran"
PLANT_TEXT = "chtypes._hook_plant.active holds the shipped _channel.active"

# Loaded with `-p` before conftest.py: a module of the package that imports
# `active` by name, as a shipped module that did so would.
PLANT = """import sys
import types

plant = types.ModuleType("chtypes._hook_plant")
exec("from chtypes._ocifetch._channel import active\\n", plant.__dict__)
sys.modules[plant.__name__] = plant
"""

# The child's one test: it proves the plant took (or was absent) in a run
# the hook did not stop.
PROBE = """import os
import sys

from chtypes._ocifetch import _channel


def test_probe() -> None:
    plant = sys.modules.get("chtypes._hook_plant")
    if os.environ["HOOK_PLANT"] == "1":
        assert plant is not None and plant.active is _channel.active
    else:
        assert plant is None
"""


def _support_modules() -> list[str]:
    """conftest.py and every module of this folder it imports, transitively."""
    found: list[str] = []
    todo = ["conftest.py"]
    while todo:
        name = todo.pop()
        if name in found:
            continue
        found.append(name)
        for node in ast.walk(ast.parse((TESTS / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                modules = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            else:
                continue
            local = (f"{m.split('.')[0]}.py" for m in modules)
            todo += [f for f in local if (TESTS / f).is_file()]
    return sorted(found)


def _without_hook(source: str) -> str:
    tree = ast.parse(source)
    kept = [n for n in tree.body if not (isinstance(n, ast.FunctionDef) and n.name == HOOK)]
    assert len(kept) == len(tree.body) - 1, f"conftest.py defines no {HOOK} to delete"
    tree.body = kept
    return ast.unparse(tree)


def _run(work: Path, *, plant: bool) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTHONPATH"] = os.pathsep.join([str(work), *filter(None, [env.get("PYTHONPATH")])])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOOK_PLANT"] = "1" if plant else "0"
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    args += ["-p", "_hook_plant"] if plant else []
    done = subprocess.run(
        [*args, str(work)], cwd=work, env=env, capture_output=True, text=True, timeout=300
    )
    return done.returncode, done.stdout + done.stderr


def test_the_session_hook_stops_a_run_whose_seams_do_not_take(tmp_path: Path) -> None:
    support = _support_modules()
    assert {"conftest.py", "_seams_sentinel.py"} <= set(support), support
    for name in support:
        shutil.copyfile(TESTS / name, tmp_path / name)
        assert (tmp_path / name).read_bytes() == (TESTS / name).read_bytes()
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "_hook_plant.py").write_text(PLANT, encoding="utf-8")
    (tmp_path / "test_probe.py").write_text(PROBE, encoding="utf-8")

    # The control: the copy, no plant. The hook runs and the probe passes.
    rc, out = _run(tmp_path, plant=False)
    assert rc == 0 and "1 passed" in out and SENTINEL_TEXT not in out, out

    # The plant: the hook stops the run at session start, naming the module.
    rc, out = _run(tmp_path, plant=True)
    assert rc != 0 and SENTINEL_TEXT in out and PLANT_TEXT in out, out
    assert "1 passed" not in out, out

    # The deletion mutant: no hook. The same plant passes, and the probe
    # proves it took.
    conftest = tmp_path / "conftest.py"
    original = conftest.read_text(encoding="utf-8")
    conftest.write_text(_without_hook(original), encoding="utf-8")
    assert conftest.read_text(encoding="utf-8") != original
    assert HOOK not in conftest.read_text(encoding="utf-8")
    rc, out = _run(tmp_path, plant=True)
    assert rc == 0 and "1 passed" in out and SENTINEL_TEXT not in out, out
