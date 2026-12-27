from typer.testing import CliRunner

from forge.cli import app
from forge.spec.load import load_spec
from tests.spec.conftest import Edit


def test_validate_accepts_a_good_spec(edit: Edit) -> None:
    path = edit()

    result = CliRunner().invoke(app, ["validate", str(path)])

    assert result.exit_code == 0
    assert "fraud-triage 2.0.0 is valid" in result.stdout
    assert load_spec(path).hash in result.stdout


def test_validate_lists_every_problem(edit: Edit) -> None:
    path = edit(("next: check_sanctions", "next: nowhere"), ("output: [risk]", "output: [nope]"))

    result = CliRunner().invoke(app, ["validate", str(path)])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert 'no step called "nowhere"' in result.stderr
    assert 'no state field called "nope"' in result.stderr
