"""The command line."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from typer.core import TyperGroup
from typer.exceptions import TyperException

from forge.generate.build import GenerateError, generate
from forge.generate.contracts import fetch
from forge.lock.release import (
    LockError,
    current,
    earlier,
    lock_path,
    read_lock,
    write_lock,
)
from forge.plan.check import Plan, compare
from forge.plan.findings import Verdict
from forge.spec.load import SpecError, load_spec
from runtime.tools import cause

FAILED, BLOCKED, WARNINGS = 1, 2, 3


class Commands(TyperGroup):
    """Exits with 1 on a wrong argument. The usual 2 means a blocked upgrade here."""

    def make_context(self, *args: Any, **extra: Any) -> Any:
        with _own_exit_code():
            return super().make_context(*args, **extra)

    def invoke(self, ctx: Any) -> Any:
        with _own_exit_code():
            return super().invoke(ctx)


@contextmanager
def _own_exit_code() -> Iterator[None]:
    try:
        yield
    except TyperException as error:
        error.exit_code = FAILED
        raise


app = typer.Typer(cls=Commands, no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """Build LangGraph agents from YAML and check upgrades before they ship."""


@app.command()
def validate(spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")]) -> None:
    """Check a spec and print its hash. Exits with 1 if anything is wrong."""
    try:
        normal = load_spec(spec)
    except SpecError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"{normal.name} {normal.version} is valid")
    typer.echo(normal.hash)


@app.command(name="generate")
def generate_command(spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")]) -> None:
    """Write the agent's Python package next to its spec. Exits with 1 if anything is wrong."""
    try:
        built = generate(spec)
    except (SpecError, GenerateError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"wrote {len(built.files)} files to {built.folder}")
    for note in built.notes:
        typer.echo(f"note: {note}")


@app.command()
def fetch_tools(
    spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")],
    server: Annotated[str, typer.Argument(help="Name of the server in agent.yaml")],
    url: Annotated[str, typer.Argument(help="Address of the MCP server")],
) -> None:
    """Save what the tools of an MCP server take and return, for generate to build from."""
    try:
        normal = load_spec(spec)
    except SpecError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    if server not in {tool.server for tool in normal.tools.values()}:
        typer.echo(f'no tool in {spec} uses a server called "{server}"', err=True)
        raise typer.Exit(1)
    try:
        listed = fetch(url)
    except Exception as error:
        typer.echo(f"cannot list the tools at {url}: {cause(error)}", err=True)
        raise typer.Exit(1) from None
    path = spec.parent / "tools" / f"{server}.json"
    path.parent.mkdir(exist_ok=True)
    text = json.dumps(listed, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")
    typer.echo(f"wrote {path}")


@app.command()
def lock(spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")]) -> None:
    """Record this version as a release. Exits with 2 if the version is too low."""
    try:
        release = current(spec)
        locked = lock_path(spec.parent, release.spec.version).exists()
        old = None if locked else earlier(spec.parent, release)
        if old is not None:
            plan = compare(old, release)
            if plan.has(Verdict.BREAKING):
                typer.echo(f"note: it cannot replace {old.spec.version} in place, see forge plan")
            if plan.version_problem or plan.has(Verdict.BLOCKED):
                _show(plan)
                raise typer.Exit(BLOCKED)
        path, release = write_lock(spec)
    except (SpecError, GenerateError, LockError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    typer.echo(f"{release.title} is locked in {path}")
    typer.echo(release.hash)


@app.command(name="plan")
def plan_command(
    spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")],
    from_: Annotated[
        Path | None,
        typer.Option("--from", help="Lock file to compare with, instead of the latest"),
    ] = None,
    accept_warnings: Annotated[
        bool, typer.Option("--accept-warnings", help="Exit with 0 if there are only warnings")
    ] = False,
) -> None:
    """Show what an upgrade would break. Exits with 0 if safe, 2 if blocked, 3 on warnings."""
    try:
        release = current(spec)
        old = read_lock(from_) if from_ else earlier(spec.parent, release)
        if old is None:
            typer.echo(f"{release.title} is the first release: there is nothing to compare with")
            return
        plan = compare(old, release)
    except (SpecError, GenerateError, LockError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    _show(plan)
    if plan.is_blocked:
        raise typer.Exit(BLOCKED)
    if plan.needs_a_look and not accept_warnings:
        raise typer.Exit(WARNINGS)


def _show(plan: Plan) -> None:
    typer.echo(f"{plan.old.title} -> {plan.new.spec.version}\n")
    for finding in plan.findings:
        typer.echo(f"{finding.verdict.value:<11}{finding.message}")
        if finding.reason:
            typer.echo(f"{'':<11}{finding.reason}")
        if finding.fix:
            typer.echo(f"{'':<11}fix: {finding.fix}")
    if not plan.findings:
        typer.echo("No changes")
    if plan.has(Verdict.BEHAVIOUR):
        typer.echo("\nBEHAVIOUR means answers may differ. Nothing has tested that yet.")
    typer.echo(f"\nVersion needed: {plan.needed.name if plan.needed else 'any'}")
    if plan.version_problem:
        typer.echo(f"BLOCKED: {plan.version_problem}")
    elif plan.is_blocked:
        typer.echo("Result: BLOCKED")
    elif plan.needs_a_look:
        typer.echo("Result: WARNINGS")
    else:
        typer.echo("Result: SAFE")
