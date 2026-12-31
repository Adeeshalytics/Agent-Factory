"""A release and its lock file: everything a later upgrade is compared with.

The lock keeps what a release was built from, not conclusions drawn from it, so a rule added later
can still judge an old release.
"""

import hashlib
import json
from functools import cached_property
from importlib.metadata import version
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

import forge
import runtime
from forge.generate.build import Design, design, outdated
from forge.generate.contracts import Contract, contracts_of
from forge.spec.models import Version
from forge.spec.normal import NormalSpec
from runtime.context import definition_hash

FORMAT = "release/v1"
FOLDER = "releases"

# What saved cases and tool calls depend on.
PACKAGES = (
    "langchain-core",
    "langchain-openai",
    "langgraph",
    "langgraph-checkpoint",
    "langgraph-checkpoint-postgres",
    "mcp",
    "psycopg",
    "pydantic",
)


class LockError(Exception):
    pass


class Release(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    spec: NormalSpec
    # As the servers described them.
    tools: dict[str, dict[str, JsonValue]]
    # What the other agents it asks take and give back, as their cards said. Left out if there are
    # none, so that a hash made before this existed still holds.
    agents: dict[str, dict[str, JsonValue]] = Field(default={}, exclude_if=lambda value: not value)
    # SHA-256 of each feature definition.
    features: dict[str, str] = {}
    # SHA-256 of the generator, the runtime library and every file in extensions/.
    code: dict[str, str] = {}
    packages: dict[str, str] = {}

    @cached_property
    def contracts(self) -> dict[str, Contract]:
        return contracts_of(self.tools, self.agents)

    @property
    def title(self) -> str:
        return f"{self.spec.name} {self.spec.version}"

    @cached_property
    def hash(self) -> str:
        return _hash({"format": FORMAT, **self.model_dump(mode="json")})

    def to_text(self) -> str:
        data = {"format": FORMAT, "hash": self.hash, **self.model_dump(mode="json")}
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def current(path: Path) -> Release:
    """The release that agent.yaml and the files around it would make now."""
    return _release(design(path))


def write_lock(path: Path) -> tuple[Path, Release]:
    """Lock the release that was built from this spec. A lock is never overwritten."""
    agent = design(path)
    if old := outdated(agent):
        raise LockError(f"{', '.join(old)} not up to date: run forge generate first")
    release = _release(agent)
    lock = lock_path(path.parent, release.spec.version)
    if lock.exists():
        if read_lock(lock).hash != release.hash:
            raise LockError(f"{release.title} is already locked and has changed since")
        return lock, release
    lock.parent.mkdir(exist_ok=True)
    lock.write_text(release.to_text(), encoding="utf-8", newline="\n")
    return lock, release


def read_lock(path: Path) -> Release:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise LockError(f"{path}: cannot read the file: {error.strerror}") from error
    except UnicodeDecodeError as error:
        raise LockError(f"{path} is not a lock file") from error
    return parse_lock(text, str(path))


def parse_lock(text: str, path: str) -> Release:
    try:
        data = json.loads(text)
    except ValueError as error:
        raise LockError(f"{path} is not a lock file") from error
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise LockError(f"{path} is not a lock file of the format {FORMAT}")
    written = data.pop("hash", None)
    if _hash(data) != written:
        raise LockError(f"{path} was changed after it was written")
    del data["format"]
    try:
        return Release.model_validate_json(json.dumps(data))
    except ValidationError as error:
        first = error.errors()[0]
        at = ".".join(map(str, first["loc"]))
        raise LockError(f"{path} cannot be read by this version of forge: {at}") from error


def earlier(folder: Path, release: Release) -> Release | None:
    """The release this one would replace: the highest that is not above it.

    A lock of the same version counts only if something has changed since.
    """
    locks = {}
    for path in (folder / FOLDER).glob("*.lock"):
        lock = read_lock(path)
        if lock.spec.version != path.stem:
            raise LockError(f"{path} holds version {lock.spec.version}")
        locks[numbers(lock.spec.version)] = lock
    mine = numbers(release.spec.version)
    below = [n for n, lock in locks.items() if n <= mine and lock.hash != release.hash]
    if not below and mine not in locks and locks:
        raise LockError(
            f"{release.title} is older than every locked release: "
            "raise the version, or name a lock with --from"
        )
    return locks[max(below)] if below else None


def lock_path(folder: Path, version: str) -> Path:
    return folder / FOLDER / f"{version}.lock"


def numbers(version: Version) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _release(agent: Design) -> Release:
    code = {
        "generator": _digest(Path(forge.__file__).parent / "generate"),
        "runtime": _digest(Path(runtime.__file__).parent),
    }
    own = agent.folder / "extensions"
    code |= {f"extensions/{name}": _hash_bytes(text) for name, text in _files(own)}
    more = ["a2a-sdk"] if agent.cards else []
    return Release(
        spec=agent.spec,
        tools=agent.tools,
        agents=agent.cards,
        features={each["name"]: definition_hash(each) for each in agent.features},
        code=code,
        packages={name: version(name) for name in [*PACKAGES, *more]},
    )


def _files(folder: Path) -> list[tuple[str, bytes]]:
    """Every file, except what Python and the system leave behind."""
    return [
        (path.relative_to(folder).as_posix(), path.read_bytes())
        for path in sorted(folder.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts and not path.name.startswith(".")
    ]


def _digest(folder: Path) -> str:
    return _hash({name: _hash_bytes(text) for name, text in _files(folder)})


def _hash_bytes(content: bytes) -> str:
    # Git may check text files out with other line endings.
    return "sha256:" + hashlib.sha256(content.replace(b"\r\n", b"\n")).hexdigest()


def _hash(data: Any) -> str:
    text = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _hash_bytes(text.encode())
