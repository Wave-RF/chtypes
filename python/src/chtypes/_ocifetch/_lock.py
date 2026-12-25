"""Lock schema 3 (docs/guides/fetch-v1.md §6, spec/fetch-v1/schema/lock3.schema.json).

Requests float; the lock is fixed. Per declared platform, it records the
request, the exact version and build, and the platform manifest/layer/bundle
digests. The index digest is informational only — `--frozen` never fetches
it, because the index is computed (layout-v2 spec §5.1), not a stored
object a later by-digest GET is guaranteed to return (PLAN M2).

Schema 1 and 2 (v0) are refused outright, never read as this shape (R4):
a v0 lock is `CHTYPES_ARTIFACT_PINNED`, naming re-lock as the fix, not a
silent "nothing pinned". So is a lock that breaks the schema, or that holds a
malformed name, platform or digest anywhere, in the entry a call reads or in
another (docs/guides/fetch-v1.md §3, "Checked names").
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace

from chtypes._ocifetch import _channel, _checked, _strict_json
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._errors import ArtifactCorruptError, ArtifactPinnedError
from chtypes._ocifetch._printed import printable_digest, printable_value

__all__ = ["Lock", "LockPin", "load_lock", "new_lock", "save_lock"]


def _shown(name: object) -> str:
    """A name of the lock, malformed or not, so that its entry can be found: as it
    stands when it is short and its characters print."""
    if isinstance(name, str) and len(name) <= 128 and name.isascii() and name.isprintable():
        return repr(name)
    return printable_value(name)


def _refused(what: str) -> ArtifactPinnedError:
    return ArtifactPinnedError(
        f"chtypes: the lock file's {what}. Re-lock with `chtypes fetch --lock`."
    )


@dataclass(frozen=True)
class LockPin:
    version: str
    build: str
    manifest: str
    layer: str
    bundle: str
    index: str | None = None

    def to_json(self) -> dict:
        doc = {
            "version": self.version,
            "build": self.build,
            "manifest": self.manifest,
            "layer": self.layer,
            "bundle": self.bundle,
        }
        if self.index is not None:
            doc["index"] = self.index
        return doc

    @classmethod
    def from_json(cls, doc: object, where: str) -> LockPin:
        """The pin that `doc` holds; `where` names its entry in a refusal."""
        names = ("version", "build", "manifest", "layer", "bundle")
        if not isinstance(doc, dict) or not all(isinstance(doc.get(n), str) for n in names):
            raise _refused(f"{where} has no version, build, manifest, layer or bundle")
        for name in ("manifest", "layer", "bundle", *(["index"] if "index" in doc else [])):
            if not _checked.is_digest(doc[name]):
                raise _refused(
                    f"{where} has a malformed {name} digest {printable_digest(doc[name])}"
                )
        return cls(
            version=doc["version"],
            build=doc["build"],
            manifest=doc["manifest"],
            layer=doc["layer"],
            bundle=doc["bundle"],
            index=doc.get("index"),
        )


@dataclass(frozen=True)
class Lock:
    schema: int
    abi: int
    platforms: tuple[str, ...]
    # spelling -> platform key -> pin
    requests: dict[str, dict[str, LockPin]]

    def to_json(self) -> dict:
        return {
            "schema": self.schema,
            "abi": self.abi,
            "platforms": list(self.platforms),
            "requests": {
                spelling: {plat: pin.to_json() for plat, pin in by_platform.items()}
                for spelling, by_platform in self.requests.items()
            },
        }

    @classmethod
    def from_json(cls, doc: object) -> Lock:
        if not isinstance(doc, dict):
            raise ArtifactPinnedError(
                "chtypes: the lock file is not a JSON object. Re-lock with "
                "`chtypes fetch --lock` to write a current one."
            )
        schema = doc.get("schema")
        if schema != C.LOCK_SCHEMA:
            raise ArtifactPinnedError(
                f"chtypes: {printable_value(schema)} is not a v1 lock file "
                f"(schema {C.LOCK_SCHEMA} expected). Re-lock with "
                f"`chtypes fetch --lock` to write a current one."
            )
        abi = doc.get("abi")
        want = _channel.abi()  # the active contract's (a dev SDK refuses every lock: rule r6)
        if abi != want:
            raise ArtifactPinnedError(
                f"chtypes: lock file is for ABI generation {printable_value(abi)}, not {want}. "
                f"Re-lock with `chtypes fetch --lock`."
            )
        platforms = doc.get("platforms")
        if not isinstance(platforms, list) or not platforms:
            raise _refused("platforms are not a list with a platform in it")
        for platform in platforms:
            if not _checked.is_platform(platform):
                raise _refused(f"platforms hold a malformed one, {_shown(platform)}")
        requests_doc = doc.get("requests")
        if not isinstance(requests_doc, dict):
            raise _refused("requests are not an object")
        requests: dict[str, dict[str, LockPin]] = {}
        for spelling, by_platform in requests_doc.items():
            request = f"request {_shown(spelling)}"
            if not _checked.is_tag(spelling):
                raise _refused(f"{request} has a malformed name")
            if not isinstance(by_platform, dict):
                raise _refused(f"{request} is not an object")
            pins = {}
            for platform, pin_doc in by_platform.items():
                where = f"{request}, platform {_shown(platform)}"
                if not _checked.is_platform(platform):
                    raise _refused(f"{where}, has a malformed platform")
                if platform not in platforms:
                    raise _refused(f"{where}, is not in its own platforms")
                pins[platform] = LockPin.from_json(pin_doc, f"{where},")
            requests[spelling] = pins
        return cls(schema=schema, abi=abi, platforms=tuple(platforms), requests=requests)

    def with_pin(self, spelling: str, platform: str, pin: LockPin) -> Lock:
        requests = {k: dict(v) for k, v in self.requests.items()}
        requests.setdefault(spelling, {})[platform] = pin
        platforms = self.platforms if platform in self.platforms else (*self.platforms, platform)
        return replace(self, platforms=platforms, requests=requests)

    def pin_for(self, spelling: str, platform: str) -> LockPin | None:
        return self.requests.get(spelling, {}).get(platform)


def new_lock(platforms: tuple[str, ...] = ()) -> Lock:
    return Lock(schema=C.LOCK_SCHEMA, abi=_channel.abi(), platforms=platforms, requests={})


def load_lock(path: str | os.PathLike[str]) -> Lock:
    """The lock file at `path`. One that repeats a key is `ArtifactCorruptError`;
    one that is not JSON is no lock this SDK follows, `ArtifactPinnedError`."""
    with open(path, "rb") as f:
        data = f.read()
    try:
        doc = _strict_json.loads(data)
        problem = ""
    except _strict_json.NotJsonError as e:
        problem = str(e)
    if problem:
        cls = ArtifactCorruptError if problem == _strict_json.DUPLICATE_KEY else ArtifactPinnedError
        raise cls(
            f"chtypes: the lock file {os.fspath(path)} is not a lock this SDK reads: {problem}. "
            f"Re-lock with `chtypes fetch --lock`."
        )
    return Lock.from_json(doc)


def save_lock(path: str | os.PathLike[str], lock: Lock) -> None:
    data = json.dumps(lock.to_json(), indent=2, sort_keys=True).encode("utf-8") + b"\n"
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=".ocifetch-lock-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
