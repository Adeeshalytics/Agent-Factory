"""The check of a pull request, on a small repository of its own."""

import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from forge.cli import app
from forge.generate.build import generate
from forge.lock.release import write_lock
from forge.review import Review, to_markdown

SANCTIONS = Path("agents/sanctions-check")
RENAME = ("analyst_check", "human_review")


def git(root: Path, *arguments: str) -> None:
    who = ("-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "core.autocrlf=false")
    subprocess.run(["git", "-C", str(root), *who, *arguments], check=True, capture_output=True)


@pytest.fixture(scope="module")
def main_branch(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repository whose main branch has released fraud-triage 1.0.0."""
    root = tmp_path_factory.mktemp("repository")
    folder = root / "agents" / "fraud-triage"
    ignored = shutil.ignore_patterns("releases", "scenarios", "sdk", "__pycache__")
    shutil.copytree("agents/fraud-triage", folder, ignore=ignored)
    shutil.rmtree(folder / "fraud_triage")
    extensions = Path("fraud_triage") / "extensions"
    shutil.copytree(Path("agents/fraud-triage") / extensions, folder / extensions)
    spec = folder / "agent.yaml"
    spec.write_text(re.sub(r"(?m)^version: .*", "version: 1.0.0", spec.read_text()))
    generate(spec)
    write_lock(spec)
    git(root, "init", "--initial-branch=main")
    git(root, "add", ".")
    git(root, "commit", "-m", "first")
    return root


@pytest.fixture
def spec(main_branch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = Path(shutil.copytree(main_branch, tmp_path / "repository"))
    monkeypatch.chdir(root)
    return Path("agents/fraud-triage/agent.yaml")


def change(spec: Path, old: str, new: str, version: str) -> None:
    text = spec.read_text().replace(old, new)
    spec.write_text(re.sub(r"(?m)^version: .*", f"version: {version}", text))


def release(spec: Path, old: str, new: str, version: str) -> None:
    change(spec, old, new, version)
    generate(spec)
    write_lock(spec)


def check(*options: str) -> Result:
    return CliRunner().invoke(app, ["review", "main", *options])


def test_a_branch_that_changes_no_agent_passes(spec: Path) -> None:
    done = check()

    assert done.exit_code == 0, done.output
    assert "## Upgrade check: SAFE" in done.stdout


def test_a_breaking_branch_is_blocked(spec: Path) -> None:
    change(spec, *RENAME, "2.0.0")

    done = check("--accept-warnings")

    assert done.exit_code == 2
    assert "### fraud-triage 1.0.0 -> 2.0.0: BLOCKED" in done.stdout
    assert 'step "analyst_check" renamed to "human_review"' in done.stdout
    assert "add the label `side-by-side`" in done.stdout


def test_a_release_in_between_does_not_hide_the_break(spec: Path) -> None:
    release(spec, *RENAME, "2.0.0")
    release(spec, "max_steps: 20", "max_steps: 30", "2.0.1")
    plan = CliRunner().invoke(app, ["plan", str(spec)])
    assert plan.exit_code == 0, "compared with the release in between, nothing breaks"

    done = check()

    assert done.exit_code == 2
    assert "fraud-triage 1.0.0 -> 2.0.1: BLOCKED" in done.stdout


def test_a_changed_or_missing_lock_is_blocked(spec: Path) -> None:
    change(spec, *RENAME, "1.0.0")
    generate(spec)
    lock = spec.parent / "releases" / "1.0.0.lock"
    lock.unlink()
    assert "a lock never changes, but 1.0.0.lock did" in check().stdout

    write_lock(spec)

    done = check("--side-by-side")
    assert done.exit_code == 2
    assert "a lock never changes, but 1.0.0.lock did" in done.stdout


def test_both_releases_may_run_if_somebody_says_so(spec: Path) -> None:
    change(spec, *RENAME, "2.0.0")
    assert check("--side-by-side").exit_code == 0

    # The version still has to say that it breaks something.
    change(spec, "", "", "1.1.0")
    done = check("--side-by-side")
    assert (done.exit_code, "it must be at least 2.0.0" in done.stdout) == (2, True)


def test_warnings_are_shown_and_can_be_let_through(spec: Path) -> None:
    change(spec, "max_steps: 20", "max_steps: 9", "1.0.1")

    assert check().exit_code == 3
    done = check("--accept-warnings", "--out=review.md")

    assert done.exit_code == 0
    assert "WARNING" in Path("review.md").read_text()


def test_a_spec_that_cannot_be_read_is_blocked(spec: Path) -> None:
    change(spec, "next: assess", "next: nowhere", "1.0.1")

    done = check()

    assert done.exit_code == 2
    assert "nowhere" in done.stdout
    assert "The agent is gone" not in done.stdout


def remove(spec: Path) -> None:
    shutil.rmtree(spec.parent)


def rename(spec: Path) -> None:
    change(spec, "name: fraud-triage", "name: other", "1.0.0")


@pytest.mark.parametrize("gone", [remove, rename])
def test_an_agent_does_not_vanish_unseen(spec: Path, gone: Callable[[Path], None]) -> None:
    gone(spec)

    done = check()

    assert done.exit_code == 3, done.output
    assert "fraud-triage 1.0.0 -> none: WARNINGS" in done.stdout


def test_a_new_agent_has_nothing_to_break(spec: Path) -> None:
    shutil.copytree(Path(__file__).parents[2] / SANCTIONS, "agents/sanctions-check")

    done = check()

    assert done.exit_code == 0, done.output
    assert "This is its first release" in done.stdout


@pytest.mark.parametrize("options", [["nowhere"], ["main", "--agents=nothing"]])
def test_a_check_that_compared_nothing_does_not_pass(spec: Path, options: list[str]) -> None:
    assert CliRunner().invoke(app, ["review", *options]).exit_code == 1


def test_text_of_the_branch_stays_inside_its_fence() -> None:
    text = to_markdown([Review("a", "1.0.0 -> 1.0.1", "SAFE", "````\n@everybody look")])

    assert "`````text\n````\n@everybody look\n`````" in text
