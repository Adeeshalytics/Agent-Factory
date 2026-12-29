import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

AGENT = Path("agents/fraud-triage")
LOOP = Path("tests/generate/loop")

Edit = Callable[[str, str, str], None]


@pytest.fixture
def demo(tmp_path: Path) -> Path:
    """A copy of the demo agent, without its generated package and locks."""
    folder = tmp_path / "demo"
    shutil.copytree(AGENT, folder, ignore=shutil.ignore_patterns("fraud_triage", "releases", "sdk"))
    return folder


@pytest.fixture
def loop(tmp_path: Path) -> Path:
    folder = tmp_path / "loop"
    shutil.copytree(LOOP, folder)
    code = folder / "refund_desk" / "extensions" / "money"
    code.mkdir(parents=True)
    (code / "rules.py").write_text(
        'def count(state):\n    return {"attempts": state["attempts"] + 1}\n'
    )
    return folder


@pytest.fixture
def edit(demo: Path) -> Edit:
    def replace(file: str, old: str, new: str) -> None:
        text = (demo / file).read_text(encoding="utf-8")
        assert text.count(old) == 1, f"{old!r} must appear once"
        (demo / file).write_text(text.replace(old, new), encoding="utf-8")

    return replace
