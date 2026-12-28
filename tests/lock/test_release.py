import json
import re
import shutil
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner, Result

from forge.cli import app
from forge.generate.build import generate
from forge.lock.release import LockError, Release, current, read_lock, write_lock

AGENT = Path("agents/fraud-triage")


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("agent") / "demo"
    shutil.copytree(AGENT, folder, ignore=shutil.ignore_patterns("fraud_triage", "releases"))
    spec = folder / "agent.yaml"
    spec.write_text(re.sub(r"(?m)^version: .*", "version: 1.0.0", spec.read_text()))
    generate(spec)
    return folder


@pytest.fixture
def spec(generated: Path, tmp_path: Path) -> Path:
    """A copy of the demo agent, generated but not locked."""
    return Path(shutil.copytree(generated, tmp_path / "demo")) / "agent.yaml"


def edit(spec: Path, old: str, new: str, version: str = "1.0.0") -> None:
    text = spec.read_text().replace(old, new).replace("version: 1.0.0", f"version: {version}")
    spec.write_text(text)
    generate(spec)


def forge(*arguments: object) -> Result:
    return CliRunner().invoke(app, [str(argument) for argument in arguments])


def test_a_lock_reads_back_as_the_same_release(spec: Path) -> None:
    path, release = write_lock(spec)

    assert path == spec.parent / "releases" / "1.0.0.lock"
    assert read_lock(path) == release == current(spec)
    assert read_lock(path).spec.hash == release.spec.hash


def test_formatting_does_not_change_the_lock(spec: Path) -> None:
    before = current(spec).to_text()
    spec.write_text(yaml.safe_dump(yaml.safe_load(spec.read_text()), sort_keys=True))
    for path in (spec.parent / "fraud_triage", spec.parent / "prompts"):
        for file in path.iterdir():
            file.write_bytes(file.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))

    assert current(spec).to_text() == before


def test_custom_code_is_part_of_the_release(spec: Path) -> None:
    before = current(spec).hash
    code = spec.parent / "fraud_triage" / "extensions" / "rules.py"
    code.parent.mkdir()
    code.write_text("LIMIT = 1\n")

    assert current(spec).hash != before
    assert "extensions/rules.py" in current(spec).code


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda text: text.replace('"write"', '"read"'), "was changed after it was written"),
        (lambda text: text[:-9], "is not a lock file"),
        (lambda text: "[]", "is not a lock file"),
        (lambda text: text.replace("release/v1", "release/v9"), "of the format release/v1"),
    ],
)
def test_a_damaged_lock_is_refused(spec: Path, damage: object, message: str) -> None:
    path, _ = write_lock(spec)
    assert callable(damage)
    path.write_text(damage(path.read_text()))

    with pytest.raises(LockError, match=message):
        read_lock(path)


def test_an_agent_that_was_not_regenerated_cannot_be_locked(spec: Path) -> None:
    spec.write_text(spec.read_text().replace("max_steps: 20", "max_steps: 30"))

    result = forge("lock", spec)

    assert result.exit_code == 1
    assert "run forge generate first" in result.stderr
    assert not (spec.parent / "releases").exists()


def test_a_locked_version_cannot_change(spec: Path) -> None:
    path, _ = write_lock(spec)
    before = path.read_bytes()
    assert forge("lock", spec).exit_code == 0
    edit(spec, "max_steps: 20", "max_steps: 30")

    result = forge("lock", spec)

    assert result.exit_code == 1
    assert "fraud-triage 1.0.0 is already locked and has changed since" in result.stderr
    assert path.read_bytes() == before


def test_a_version_that_is_too_low_is_not_locked(spec: Path) -> None:
    write_lock(spec)
    edit(spec, "analyst_check", "human_review", version="1.1.0")

    result = forge("lock", spec)

    assert result.exit_code == 2
    assert "version 1.1.0 is too low: it must be at least 2.0.0" in result.stdout
    assert len(list((spec.parent / "releases").iterdir())) == 1


def test_locking_a_breaking_release_does_not_hide_the_break(spec: Path) -> None:
    write_lock(spec)
    edit(spec, "analyst_check", "human_review", version="2.0.0")
    before = forge("plan", spec)

    locked = forge("lock", spec)

    assert "it cannot replace 1.0.0 in place" in locked.stdout
    assert before.exit_code == 2
    assert forge("plan", spec).stdout == before.stdout


@pytest.mark.parametrize(
    ("old", "new", "version", "exit_code", "result"),
    [
        ("", "", "1.0.0", 0, "first release"),
        ("", "", "1.0.1", 0, "No changes"),
        ("max_steps: 20", "max_steps: 30", "1.0.1", 0, "Result: SAFE"),
        ("max_steps: 20", "max_steps: 30", "1.0.0", 2, "it must be at least 1.0.1"),
        ("max_steps: 20", "max_steps: 9", "1.0.1", 3, "Result: WARNINGS"),
        ("name: fixed-rules", "name: other", "1.0.1", 3, "The two releases were not compared"),
        ("analyst_check", "human_review", "2.0.0", 2, "Result: BLOCKED"),
        ("next: assess", "next: nowhere", "1.0.1", 1, ""),
        ("guardrails:", "context: {features: [a]}\nguardrails:", "1.0.1", 1, ""),
    ],
)
def test_plan_exit_codes(
    spec: Path, old: str, new: str, version: str, exit_code: int, result: str
) -> None:
    own = Path("fraud_triage") / "extensions"
    shutil.copytree(AGENT / own, spec.parent / own)
    write_lock(spec)
    text = spec.read_text().replace(old, new) if old else spec.read_text()
    spec.write_text(text.replace("version: 1.0.0", f"version: {version}"))

    done = forge("plan", spec)

    assert done.exit_code == exit_code, done.output
    assert result in done.stdout
    accepted = forge("plan", spec, "--accept-warnings").exit_code
    assert accepted == (0 if exit_code == 3 else exit_code)


def test_plan_compares_with_the_latest_earlier_release(spec: Path) -> None:
    write_lock(spec)
    for steps, version in ((30, "1.2.0"), (40, "1.10.0"), (50, "3.0.0")):
        text = spec.read_text().splitlines(keepends=True)
        lines = [f"  max_steps: {steps}\n" if "max_steps" in line else line for line in text]
        lines = [f"version: {version}\n" if line.startswith("version") else line for line in lines]
        spec.write_text("".join(lines))
        generate(spec)
        write_lock(spec)
    spec.write_text(spec.read_text().replace("version: 3.0.0", "version: 2.0.0"))

    assert "fraud-triage 1.10.0 -> 2.0.0" in forge("plan", spec).stdout
    first = spec.parent / "releases" / "1.0.0.lock"
    assert "max_steps raised from 20 to 50" in forge("plan", spec, "--from", first).stdout
    spec.write_text(spec.read_text().replace("version: 2.0.0", "version: 0.9.0"))
    assert "older than every locked release" in forge("plan", spec).stderr


def test_plan_refuses_another_agent_and_a_missing_lock(spec: Path) -> None:
    path, release = write_lock(spec)
    spec_of_other = release.spec.model_copy(update={"name": "other"})
    path.write_text(Release(spec=spec_of_other, tools=release.tools).to_text())

    assert "are different agents" in forge("plan", spec, "--from", path).stderr
    missing = forge("plan", spec, "--from", spec.parent / "nothing.lock")
    assert (missing.exit_code, "cannot read the file" in missing.stderr) == (1, True)


@pytest.mark.parametrize("arguments", [["plan"], ["plan", "a", "--nope"], ["nope"], []])
def test_a_wrong_command_does_not_look_like_a_blocked_upgrade(arguments: list[str]) -> None:
    assert forge(*arguments).exit_code == 1


def test_the_committed_lock_belongs_to_the_committed_agent() -> None:
    release = current(AGENT / "agent.yaml")
    lock = read_lock(AGENT / "releases" / f"{release.spec.version}.lock")

    assert lock.spec == release.spec
    listed = json.loads((AGENT / "tools" / "bank.json").read_text())["tools"]
    assert lock.tools == {tool["name"]: tool for tool in listed}
