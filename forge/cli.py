"""The command line."""

import json
from pathlib import Path
from typing import Annotated

import typer

from forge.generate.build import GenerateError, generate
from forge.generate.contracts import fetch
from forge.spec.load import SpecError, load_spec
from runtime.tools import cause

app = typer.Typer(no_args_is_help=True, add_completion=False)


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
