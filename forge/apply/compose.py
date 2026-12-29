"""Builds the image of a release and runs it with Docker Compose."""

import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import forge
from forge.generate.build import package_name
from forge.lock.release import Release

LABEL = "agent.release"
ROOT = Path(forge.__file__).parent.parent
DOCKERFILE = Path("deploy") / "agent.Dockerfile"
SHARED = ("pyproject.toml", "uv.lock", "runtime")


class DeployError(Exception):
    pass


class Compose:
    """Runs the compose.yaml of the agent once for each release, and its router.yaml once."""

    def __init__(self, folder: Path, agent: str) -> None:
        self._folder = folder
        self._agent = agent
        self._project = os.environ.get("AGENT_PROJECT", agent)

    def build(self, release: Release) -> None:
        package = package_name(release.spec)
        with _context() as context:
            _copy(self._folder / package, context / package)
            (context / "release.lock").write_text(release.to_text(), encoding="utf-8", newline="\n")
            _build(context, image(release), release.hash, package)

    def find_image(self, release: Release) -> str | None:
        name = image(release)
        return name if _is_built(name, release.hash) else None

    def is_deployed(self) -> bool:
        return bool(self._containers("label=com.docker.compose.service=router"))

    def start_router(self) -> None:
        """Start the router, or replace it if its code has changed since."""
        with _context() as context:
            digest = _digest(context)
            name = f"agent-factory/router:{digest[:12]}"
            _build(context, name, digest)
        self._up("router.yaml", ROUTER_IMAGE=name, AGENT_NAME=self._agent)

    def start(self, release: Release) -> None:
        """Start a release next to whatever runs now, and wait until it answers."""
        self._up("compose.yaml", **self._release(release.spec.version, image(release)))

    def stop(self, version: str) -> None:
        self._compose("compose.yaml", "down", **self._release(version, "none"))

    def started(self) -> list[str]:
        """The versions that have a container, running or not."""
        return sorted(set(self._containers("label=agent.version")))

    def _containers(self, condition: str) -> list[str]:
        found = _docker(
            "ps", "--all", f"--filter=label=agent.name={self._project}", f"--filter={condition}",
            '--format={{.Label "agent.version"}};',
        )  # fmt: skip
        return [line.rstrip(";") for line in found.splitlines()]

    def _release(self, version: str, image: str) -> dict[str, str]:
        return {
            "AGENT_VERSION": version,
            "AGENT_SLOT": version.replace(".", "-"),
            "AGENT_IMAGE": image,
        }

    def _up(self, file: str, **environment: str) -> None:
        try:
            self._compose(file, "up", "--detach", "--wait", "--wait-timeout=90", **environment)
        except DeployError as error:
            said = self._compose(file, "logs", "--no-log-prefix", "--tail=5", **environment)
            raise DeployError(f"{error}\n{said}") from error

    def _compose(self, file: str, *arguments: str, **environment: str) -> str:
        environment["AGENT_PROJECT"] = self._project
        return _docker("compose", f"--file={self._folder / file}", *arguments, **environment)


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


def _is_built(name: str, label: str) -> bool:
    """Whether the image is here and was built from exactly the same."""
    show = f'{{{{index .Config.Labels "{LABEL}"}}}}'
    try:
        return _docker("image", "inspect", f"--format={show}", name) == label
    except DeployError:
        return False


def _build(context: Path, name: str, label: str, package: str = "") -> None:
    if _is_built(name, label):
        return
    _docker(
        "build", "--quiet", f"--tag={name}", f"--label={LABEL}={label}",
        f"--build-arg=PACKAGE={package}", f"--file={ROOT / DOCKERFILE}", str(context),
    )  # fmt: skip


def image(release: Release) -> str:
    return f"agent-factory/{release.spec.name}:{release.spec.version}"


def _copy(source: Path, target: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    else:
        shutil.copy(source, target)


def _docker(*arguments: str, **environment: str) -> str:
    try:
        done = subprocess.run(
            ["docker", *arguments],
            env={**os.environ, **environment},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        raise DeployError("docker was not found") from None
    if done.returncode != 0:
        lines = [line for line in done.stderr.splitlines() if line.strip()]
        raise DeployError(f"docker {arguments[0]} failed: {' '.join(lines[-3:])}")
    return done.stdout.strip()
