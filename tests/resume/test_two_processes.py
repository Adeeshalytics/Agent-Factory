"""The same result when each release runs in its own process, so nothing is shared in memory."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

EXPECTED = {
    "no change": "COMPLETED",
    "paused step renamed": "STRANDED_SILENT",
    "paused step under both names": "COMPLETED",
}


def run_release(action: str, change: str, thread_id: str) -> str:
    done = subprocess.run(
        [sys.executable, "-m", "tests.resume.release_process", action, change, thread_id],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def upgrade(change: str) -> str:
    thread_id = str(uuid4())
    run_release("pause", "no change", thread_id)
    return run_release("resume", change, thread_id)


def test_upgrades_across_processes(checkpoint_tables: None) -> None:
    # Each case has its own thread ID, so the three can run side by side.
    with ThreadPoolExecutor(max_workers=len(EXPECTED)) as pool:
        outcomes = dict(zip(EXPECTED, pool.map(upgrade, EXPECTED), strict=True))

    assert outcomes == EXPECTED
