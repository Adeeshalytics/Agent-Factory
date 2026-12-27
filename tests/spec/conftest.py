import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

FULL = Path(__file__).parent / "full"

# Replaces one piece of the full example and returns the path of the edited spec.
Edit = Callable[..., Path]


@pytest.fixture
def edit(tmp_path: Path) -> Edit:
    shutil.copytree(FULL, tmp_path, dirs_exist_ok=True)
    path = tmp_path / "agent.yaml"

    def apply(*changes: tuple[str, str]) -> Path:
        text = path.read_text(encoding="utf-8")
        for old, new in changes:
            assert text.count(old) == 1, f"{old!r} must appear exactly once"
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")
        return path

    return apply
