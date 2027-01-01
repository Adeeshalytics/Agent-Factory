"""What stops a release before anything is built or pushed."""

import re
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from forge.apply.images import DeployError
from forge.cli import app
from forge.publish import Signer, Toolbox, forge_version

TAG = f"--tag=v{forge_version()}"


@pytest.fixture(autouse=True)
def nothing_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*arguments: str, **environment: str) -> str:
        raise AssertionError(f"it ran docker {arguments}")

    monkeypatch.setattr("forge.publish.docker", refuse)
    for name in ("GITHUB_WORKFLOW_REF", "ACTIONS_ID_TOKEN_REQUEST_URL"):
        monkeypatch.delenv(name, raising=False)


def refused(tmp_path: Path, *options: str) -> str:
    fixed = ["publish", "--registry=nowhere.invalid", f"--out={tmp_path / 'dist'}"]
    done = CliRunner().invoke(app, [*fixed, *options])
    assert done.exit_code == 1, done.output
    assert not (tmp_path / "dist").exists()
    return done.stderr


def test_a_tag_that_does_not_fit_the_version(tmp_path: Path) -> None:
    assert "does not fit version" in refused(tmp_path, "--tag=v99.0.0")


def test_an_agent_that_is_not_locked(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    shutil.copytree("agents/sanctions-check", agents / "sanctions-check")
    spec = agents / "sanctions-check" / "agent.yaml"
    spec.write_text(re.sub(r"(?m)^version: .*", "version: 9.0.0", spec.read_text()))

    assert "run forge lock first" in refused(tmp_path, TAG, f"--agents={agents}")


def test_generated_code_that_is_out_of_date(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    shutil.copytree("agents/sanctions-check", agents / "sanctions-check")
    graph = agents / "sanctions-check" / "sanctions_check" / "graph.py"
    graph.write_text(graph.read_text() + "# by hand\n")

    refused(tmp_path, TAG, f"--agents={agents}")


def test_a_folder_without_agents(tmp_path: Path) -> None:
    assert "there is no agent" in refused(tmp_path, TAG, f"--agents={tmp_path}")


def test_without_a_key_outside_github(tmp_path: Path) -> None:
    assert "name a --key" in refused(tmp_path, TAG)


def test_only_tags_of_this_workflow_are_trusted(tmp_path: Path) -> None:
    here = "someone/project/.github/workflows/release.yml"
    environment = {
        "GITHUB_WORKFLOW_REF": f"{here}@refs/tags/v1.0.0",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.com",
    }
    asked: list[str] = []

    class Tools(Toolbox):
        def run(self, tool: str, *arguments: str) -> str:
            asked.extend(arguments)
            raise DeployError("no signature")

    signer = Signer(Tools(tmp_path), None, environment)
    with pytest.raises(DeployError):
        signer.verify("image")

    option = next(each for each in asked if each.startswith("--certificate-identity-regexp="))
    trusted = option.partition("=")[2]
    assert re.search(trusted, f"https://github.com/{here}@refs/tags/v2.0.1")
    for other in (
        f"https://github.com/{here}@refs/heads/main",
        f"https://github.com/{here}@refs/pull/1/merge",
        f"https://github.com/{here}@refs/tags/v1.0.0/x",
        "https://github.com/someone/project/.github/workflows/ci.yml@refs/tags/v1.0.0",
        f"https://github.com/evil/{here}@refs/tags/v1.0.0",
    ):
        assert not re.search(trusted, other)
