"""The command line."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from typer.core import TyperGroup
from typer.exceptions import TyperException

from forge.apply.agent import AgentError, RunningAgent
from forge.apply.compose import Compose, DeployError
from forge.apply.upgrade import ApplyError, NewPlanNeeded, SavedPlan, apply, findings_of, locked
from forge.generate.build import GenerateError, generate
from forge.generate.contracts import fetch
from forge.lock.release import (
    LockError,
    current,
    earlier,
    lock_path,
    numbers,
    read_lock,
    write_lock,
)
from forge.plan.check import Plan, compare
from forge.plan.findings import Verdict
from forge.spec.load import SpecError, load_spec
from runtime.tools import cause

FAILED, BLOCKED, WARNINGS = 1, 2, 3

# The value the demo's compose.yaml falls back to. A real agent sets ADMIN_TOKEN.
LOCAL_TOKEN = "local-admin"
Token = Annotated[str, typer.Option(envvar="ADMIN_TOKEN", help="Admin token of the running agent")]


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
    url: Annotated[
        str | None,
        typer.Option(help="Address of the running agent, to compare with it and count its cases"),
    ] = None,
    out: Annotated[
        Path | None, typer.Option(help="Save the plan here for forge apply. Needs --url")
    ] = None,
    token: Token = LOCAL_TOKEN,
    side_by_side: Annotated[
        bool,
        typer.Option("--side-by-side", help="Keep the old release until its cases are finished"),
    ] = False,
    accept_warnings: Annotated[
        bool, typer.Option("--accept-warnings", help="Exit with 0 if there are only warnings")
    ] = False,
) -> None:
    """Show what an upgrade would break. Exits with 0 if safe, 2 if blocked, 3 on warnings."""
    if (from_ and url) or (out and not url):
        raise typer.BadParameter("use --from or --url, not both, and --out only with --url")
    try:
        release = current(spec)
        waiting = None
        if url:
            old = None
            if Compose(spec.parent, release.spec.name).is_deployed():
                agent = RunningAgent(url, token)
                old, everywhere = agent.current(), agent.waiting()
                waiting = everywhere.get(old.spec.version, {}) if old else None
        else:
            old = read_lock(from_) if from_ else earlier(spec.parent, release)
        plan = compare(old, release, waiting, side_by_side) if old else None
    except (SpecError, GenerateError, LockError, AgentError, DeployError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    if plan is None:
        typer.echo(f"{release.title} is the first release: there is nothing to compare with")
    else:
        _show(plan, waiting)
        if plan.is_blocked:
            if not side_by_side and not compare(plan.old, release, waiting, True).is_blocked:
                typer.echo(
                    f"\nIt can run next to {plan.old.spec.version}, which then finishes its own "
                    "cases: add --side-by-side"
                )
            raise typer.Exit(BLOCKED)
    if url and out:
        SavedPlan(
            spec=spec.resolve().as_posix(),
            url=url,
            new=release.hash,
            old=old.hash if old else None,
            findings=findings_of(plan),
            side_by_side=side_by_side,
        ).write(out)
        typer.echo(f"\nSaved in {out}. Nothing has changed yet: run forge apply {out}")
    if plan is None:
        return
    if plan.needs_a_look and not accept_warnings:
        raise typer.Exit(WARNINGS)


@app.command(name="apply")
def apply_command(
    plan: Annotated[Path, typer.Argument(help="Plan saved by forge plan --out")],
    accept_warnings: Annotated[
        bool, typer.Option("--accept-warnings", help="Apply a plan that has warnings")
    ] = False,
    token: Token = LOCAL_TOKEN,
) -> None:
    """Switch to the new release, or stay with the running one if anything goes wrong."""
    try:
        saved = SavedPlan.read(plan)
        if not accept_warnings and any(verdict != "SAFE" for verdict, _ in saved.findings):
            typer.echo("the plan has warnings: look at them, then add --accept-warnings", err=True)
            raise typer.Exit(WARNINGS)
        spec = Path(saved.spec)
        new = locked(spec)
        deployer = Compose(spec.parent, new.spec.name)
        apply(saved, new, RunningAgent(saved.url, token), deployer, typer.echo)
    except NewPlanNeeded as error:
        typer.echo(f"{error}: run forge plan again", err=True)
        raise typer.Exit(BLOCKED) from None
    except (
        SpecError, GenerateError, LockError, AgentError, DeployError, ApplyError
    ) as error:  # fmt: skip
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None


@app.command()
def status(
    url: Annotated[str, typer.Argument(help="Address of the running agent")],
    token: Token = LOCAL_TOKEN,
) -> None:
    """Show the releases of a running agent and where their cases wait."""
    try:
        agent = RunningAgent(url, token)
        states, waiting = agent.states(), agent.waiting()
    except AgentError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    for version in sorted(states, key=numbers):
        if states[version] in ("open", "closed", "draining"):
            typer.echo(f"{version:<10}{states[version]:<10}{_places(waiting.get(version, {}))}")


def _places(waiting: dict[str, int]) -> str:
    return ", ".join(f'{count} at "{step}"' for step, count in waiting.items()) or "none"


def _show(plan: Plan, waiting: dict[str, int] | None = None) -> None:
    typer.echo(f"{plan.old.title} -> {plan.new.spec.version}")
    if waiting is not None:
        typer.echo(f"Waiting cases: {_places(waiting)}")
    typer.echo()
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
