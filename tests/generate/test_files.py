"""What the generator writes, and what it refuses to overwrite."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from forge.cli import app
from forge.generate.build import GenerateError, design, generate, outdated
from tests.generate.conftest import AGENT


def package(folder: Path) -> dict[str, bytes]:
    """Everything that is generated."""
    found = [*(folder / "fraud_triage").glob("*.*"), *(folder / "sdk").glob("*.*")]
    return {path.name: path.read_bytes() for path in sorted(found)}


def test_the_committed_agent_is_up_to_date(demo: Path) -> None:
    generate(demo / "agent.yaml")

    # Git may check text files out with other line endings.
    committed = {n: text.replace(b"\r\n", b"\n") for n, text in package(AGENT).items()}
    assert package(demo) == committed


def test_reordering_the_spec_changes_no_file(demo: Path) -> None:
    generate(demo / "agent.yaml")
    before = package(demo)
    spec = yaml.safe_load((demo / "agent.yaml").read_text())
    first, *others = spec["steps"]
    spec["steps"] = [first, *reversed(others)]
    spec["tools"].reverse()
    spec["state"] = dict(reversed(spec["state"].items()))
    spec["state"]["risk"]["values"].reverse()
    (demo / "agent.yaml").write_text(yaml.safe_dump(spec, sort_keys=True))

    generate(demo / "agent.yaml")

    assert package(demo) == before


def test_an_edited_file_stops_the_build_and_nothing_is_written(demo: Path) -> None:
    generate(demo / "agent.yaml")
    nodes = demo / "fraud_triage" / "nodes.py"
    nodes.write_text(nodes.read_text() + "\n# a quick fix\n", newline="\n")
    (demo / "fraud_triage" / "graph.py").unlink()
    before = package(demo)

    with pytest.raises(GenerateError, match="nodes.py was edited by hand"):
        generate(demo / "agent.yaml")

    assert package(demo) == before


@pytest.mark.parametrize("name", ["openapi.json", "fraud_triage_client.ts"])
def test_an_edited_api_file_stops_the_build_too(demo: Path, name: str) -> None:
    generate(demo / "agent.yaml")
    [path] = demo.glob(f"*/{name}")
    path.write_text(path.read_text().replace("Start a case", "Begin"), newline="\n")

    with pytest.raises(GenerateError, match=f"{name} was edited by hand"):
        generate(demo / "agent.yaml")


def test_the_second_committed_agent_is_up_to_date_too() -> None:
    assert outdated(design(Path("agents/sanctions-check/agent.yaml"))) == []


def test_a_file_forge_did_not_write_is_never_overwritten(demo: Path) -> None:
    (demo / "fraud_triage").mkdir()
    (demo / "fraud_triage" / "nodes.py").write_text("mine = True\n")

    with pytest.raises(GenerateError, match="nodes.py was not written by forge"):
        generate(demo / "agent.yaml")

    assert package(demo) == {"nodes.py": (demo / "fraud_triage" / "nodes.py").read_bytes()}


def test_windows_line_endings_are_not_an_edit(demo: Path) -> None:
    generate(demo / "agent.yaml")
    before = package(demo)
    for name, text in before.items():
        [path] = demo.glob(f"*/{name}")
        path.write_bytes(text.replace(b"\n", b"\r\n"))

    generate(demo / "agent.yaml")

    assert package(demo) == before


def test_extensions_are_never_touched(demo: Path) -> None:
    mine = demo / "fraud_triage" / "extensions" / "mine.py"
    mine.parent.mkdir(parents=True)
    mine.write_text("x = 1\n")

    generate(demo / "agent.yaml")

    assert [path.name for path in mine.parent.iterdir()] == ["mine.py"]
    assert mine.read_text() == "x = 1\n"


def test_a_generated_file_that_is_no_longer_needed_is_removed(demo: Path) -> None:
    generate(demo / "agent.yaml")
    folder = demo / "fraud_triage"
    (folder / "old.py").write_bytes((folder / "nodes.py").read_bytes())

    generate(demo / "agent.yaml")

    assert not (folder / "old.py").exists()


def test_the_command_reports_problems_and_exits_with_1(demo: Path) -> None:
    run = CliRunner().invoke(app, ["generate", str(demo / "agent.yaml")])
    assert run.exit_code == 0, run.output
    assert "fraud_triage" in run.stdout

    (demo / "tools" / "bank.json").unlink()
    run = CliRunner().invoke(app, ["generate", str(demo / "agent.yaml")])
    assert run.exit_code == 1
    assert "forge fetch-tools" in run.stderr


def test_a_step_may_have_any_name(demo: Path) -> None:
    spec = demo / "agent.yaml"
    spec.write_text(spec.read_text().replace("gather_context", "step"))
    package = generate(spec).folder

    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--import-mode=importlib", str(package)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(demo)},
        cwd=demo,
    )

    assert done.returncode == 0, done.stdout
