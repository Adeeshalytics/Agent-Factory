"""Runs scenarios on a release: the new one from its files, the old one in its own image."""

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from forge.apply.compose import Compose
from forge.behaviour.scenarios import Scenario
from forge.behaviour.score import Scores, score
from forge.generate.build import lay_out, package_name
from forge.lock.release import Release

INSIDE = (Path(__file__).parent / "inside.py").read_text(encoding="utf-8")


class RunError(Exception):
    """The scenarios could not be run, so they say nothing about the release."""


def run_new(
    spec: Path, scenarios: Sequence[Scenario], runs: int, all_may_fail: bool = False
) -> Scores:
    """Test what the files give now, whether or not that has been generated."""
    with tempfile.TemporaryDirectory() as name:
        package = lay_out(spec, Path(name))
        command = [sys.executable, "-c", INSIDE, package]
        quiet = {"LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false"}
        environment = {**os.environ, **quiet, "PYTHONDONTWRITEBYTECODE": "1"}
        job = _job(scenarios, runs, os.environ)
        return _run(command, job, scenarios, name, environment, all_may_fail)


def run_old(
    release: Release, compose: Compose, scenarios: Sequence[Scenario], runs: int
) -> Scores | None:
    """Test a release as it was built. Nothing if its image is not on this computer."""
    image = compose.find_image(release)
    if image is None:
        return None
    command = ["docker", "run", "--rm", "--interactive"]
    if release.spec.model.provider == "fake":
        command.append("--network=none")
    else:
        command.append("--add-host=host.docker.internal:host-gateway")
    command += [image, ".venv/bin/python", "-c", INSIDE, package_name(release.spec)]
    job = _job(scenarios, runs, os.environ)
    for here in ("127.0.0.1", "localhost"):
        job["model_url"] = job["model_url"].replace(f"//{here}", "//host.docker.internal")
    return _run(command, job, scenarios)


def _job(
    scenarios: Sequence[Scenario], runs: int, environment: Mapping[str, str]
) -> dict[str, Any]:
    return {
        "runs": runs,
        "model_url": environment.get("MODEL_URL", ""),
        "model_key": environment.get("MODEL_API_KEY", "unused"),
        "scenarios": [
            scenario.model_dump(mode="json", include={"given", "tools", "answers"})
            for scenario in scenarios
        ],
    }


def _run(
    command: list[str],
    job: dict[str, Any],
    scenarios: Sequence[Scenario],
    folder: str | None = None,
    environment: dict[str, str] | None = None,
    all_may_fail: bool = False,
) -> Scores:
    done = subprocess.run(
        command,
        input=json.dumps(job).encode(),
        capture_output=True,
        cwd=folder,
        env=environment,
    )
    if done.returncode != 0:
        said = done.stderr.decode(errors="replace").strip().splitlines()
        raise RunError(f"the scenarios could not be run: {' '.join(said[-2:])}")
    results = json.loads(done.stdout)
    errors = [run["error"] for each in results for run in each]
    if all(errors) and not all_may_fail:
        # Most likely the model cannot be reached. That is not a bad answer.
        raise RunError(f"every scenario run stopped with an error, first: {errors[0]}")
    return {
        scenario.name: [score(scenario, run) for run in each]
        for scenario, each in zip(scenarios, results, strict=True)
    }
