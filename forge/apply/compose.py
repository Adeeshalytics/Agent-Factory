"""Builds the image of a release and runs it with Docker Compose."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import forge
from forge.generate.build import package_name
from forge.lock.release import Release

LABEL = "agent.release"
ROOT = Path(forge.__file__).parent.parent
SHARED = ("pyproject.toml", "uv.lock", "runtime")


class DeployError(Exception):
    pass


class Compose:
    """Runs the compose.yaml in the folder of the agent."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._file = folder / "compose.yaml"

    def build(self, release: Release) -> None:
        if self.has(release):
            return
        missing = [name for name in (*SHARED, "deploy") if not (ROOT / name).exists()]
        if missing:
            raise DeployError(f"{ROOT} has no {', '.join(missing)}: run forge from its repository")
        package = package_name(release.spec)
        with tempfile.TemporaryDirectory() as name:
            context = Path(name)
            for shared in SHARED:
                _copy(ROOT / shared, context / shared)
            _copy(self._folder / package, context / package)
            (context / "release.lock").write_text(release.to_text(), encoding="utf-8", newline="\n")
            options = [f"--tag={image(release)}", f"--label={LABEL}={release.hash}"]
            dockerfile = ROOT / "deploy" / "agent.Dockerfile"
            _docker(
                "build", "--quiet", *options, f"--build-arg=PACKAGE={package}",
                f"--file={dockerfile}", str(context),
            )  # fmt: skip

    def has(self, release: Release) -> bool:
        """Whether the image is here and was built from exactly this release."""
        label = f'{{{{index .Config.Labels "{LABEL}"}}}}'
        try:
            return _docker("image", "inspect", f"--format={label}", image(release)) == release.hash
        except DeployError:
            return False

    def is_deployed(self) -> bool:
        return bool(self._compose("ps", "--all", "--quiet", release=None))

    def start(self, release: Release) -> None:
        """Replace whatever runs now, and wait until the new container answers."""
        try:
            self._compose("up", "--detach", "--wait", "--wait-timeout=90", release=release)
        except DeployError as error:
            said = self._compose("logs", "--no-log-prefix", "--tail=5", release=release)
            raise DeployError(f"{error}\n{said}") from error

    def _compose(self, *arguments: str, release: Release | None) -> str:
        # Compose wants a value even for a command that does not use it.
        name = image(release) if release else "none"
        return _docker("compose", f"--file={self._file}", *arguments, AGENT_IMAGE=name)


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
