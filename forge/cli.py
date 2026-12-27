"""The command line."""

from pathlib import Path
from typing import Annotated

import typer

from forge.spec.load import SpecError, load_spec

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
