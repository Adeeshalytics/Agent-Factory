"""Builds the images of releases and of the router, wherever they run later."""

import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

import forge
from forge.generate.build import package_name
from forge.lock.release import Release

LABEL = "agent.release"
ROOT = Path(forge.__file__).parent.parent
DOCKERFILE = Path("deploy") / "agent.Dockerfile"
SHARED = ("pyproject.toml", "uv.lock", "runtime")


class DeployError(Exception):
    pass


class Images(Protocol):
    def find_image(self, release: Release) -> str | None: ...


class Published:
    """Images that are on this computer or in a registry."""

    def __init__(self, registry: str) -> None:
        self._registry = registry

    def find_image(self, release: Release) -> str | None:
        name = image(release)
        if is_built(name, release.hash):
            return name
        if not self._registry:
            return None
        # Perhaps somebody else has built it.
        far = f"{self._registry}/{name}"
        try:
            docker("pull", "--quiet", far)
        except DeployError:
            return None
        return far if is_built(far, release.hash) else None


def build_release(folder: Path, release: Release) -> str:
    """The image of a release, from the folder of its agent. Nothing happens if it is there."""
    with release_context(folder, release) as context:
        _build(context, image(release), release.hash, package_name(release.spec))
    return image(release)


def build_router() -> str:
    """The image of the router, which has another name whenever its code has changed."""
    with router_context() as (context, digest):
        name = f"agent-factory/router:{digest[:12]}"
        _build(context, name, digest)
    return name


@contextmanager
def release_context(folder: Path, release: Release) -> Iterator[Path]:
    """A folder with everything that goes into the image of a release."""
    package = package_name(release.spec)
    with _context() as context:
        _copy(folder / package, context / package)
        (context / "release.lock").write_text(release.to_text(), encoding="utf-8", newline="\n")
        yield context


@contextmanager
def router_context() -> Iterator[tuple[Path, str]]:
    """The same for the router, and the digest of it."""
    with _context() as context:
        yield context, _digest(context)


def build_options(label: str, package: str = "") -> list[str]:
    return [
        f"--label={LABEL}={label}",
        f"--build-arg=PACKAGE={package}",
        f"--file={ROOT / DOCKERFILE}",
    ]


@contextmanager
def _context() -> Iterator[Path]:
    """A folder with everything a build needs, except the agent itself."""
    missing = [name for name in (*SHARED, "deploy") if not (ROOT / name).exists()]
    if missing:
        raise DeployError(f"{ROOT} has no {', '.join(missing)}: run forge from its repository")
    with tempfile.TemporaryDirectory() as name:
        context = Path(name)
        for shared in SHARED:
            _copy(ROOT / shared, context / shared)
        yield context


def _digest(folder: Path) -> str:
    digest = hashlib.sha256((ROOT / DOCKERFILE).read_bytes())
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
            digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def is_built(name: str, label: str) -> bool:
    """Whether the image is here and was built from exactly the same."""
    show = f'{{{{index .Config.Labels "{LABEL}"}}}}'
    try:
        return docker("image", "inspect", f"--format={show}", name) == label
    except DeployError:
        return False


def _build(context: Path, name: str, label: str, package: str = "") -> None:
    if is_built(name, label):
        return
    options = build_options(label, package)
    docker("build", "--quiet", f"--tag={name}", *options, str(context))


def image(release: Release) -> str:
    return f"agent-factory/{release.spec.name}:{release.spec.version}"


def _copy(source: Path, target: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    else:
        shutil.copy(source, target)


def docker(*arguments: str, **environment: str) -> str:
    return run("docker", *arguments, **environment)


def run(program: str, *arguments: str, given: str | None = None, **environment: str) -> str:
    """Run another program and return what it says, or raise why it failed."""
    try:
        done = subprocess.run(
            [program, *arguments],
            input=given,
            env={**os.environ, **environment},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        raise DeployError(f"{program} was not found") from None
    if done.returncode != 0:
        lines = [line for line in done.stderr.splitlines() if line.strip()]
        action = next((each for each in arguments if not each.startswith("-")), "")
        raise DeployError(f"{program} {action} failed: {' '.join(lines[-3:])}")
    return done.stdout.strip()
