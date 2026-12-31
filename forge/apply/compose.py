"""Runs releases with Docker Compose."""

import os
from pathlib import Path

from forge.apply.images import (
    DeployError,
    build_release,
    build_router,
    docker,
    image,
    is_built,
)
from forge.lock.release import Release


class Compose:
    """Runs the compose.yaml of the agent once for each release, and its router.yaml once."""

    def __init__(self, folder: Path, agent: str) -> None:
        self._folder = folder
        self._agent = agent
        self._project = os.environ.get("AGENT_PROJECT", agent)

    def build(self, release: Release) -> None:
        build_release(self._folder, release)

    def find_image(self, release: Release) -> str | None:
        name = image(release)
        return name if is_built(name, release.hash) else None

    def is_deployed(self) -> bool:
        return bool(self._containers("label=com.docker.compose.service=router"))

    def start_router(self) -> None:
        """Start the router, or replace it if its code has changed since."""
        self._up("router.yaml", ROUTER_IMAGE=build_router(), AGENT_NAME=self._agent)

    def start(self, release: Release) -> None:
        """Start a release next to whatever runs now, and wait until it answers."""
        self._up("compose.yaml", **self._release(release.spec.version, image(release)))

    def stop(self, version: str) -> None:
        self._compose("compose.yaml", "down", **self._release(version, "none"))

    def started(self) -> list[str]:
        """The versions that have a container, running or not."""
        return sorted(set(self._containers("label=agent.version")))

    def _containers(self, condition: str) -> list[str]:
        found = docker(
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
        return docker("compose", f"--file={self._folder / file}", *arguments, **environment)
