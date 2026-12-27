"""Pause or resume one case in this process: release_process.py pause|resume <change> <thread>."""

import sys

from langchain_core.runnables import RunnableConfig

from tests.resume.harness import pause_case, resume_case
from tests.resume.upgrades import STEP_UPGRADES

if __name__ == "__main__":
    action, change, thread_id = sys.argv[1:]
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
    if action == "pause":
        pause_case(config, STEP_UPGRADES[change])
    else:
        print(resume_case(config, STEP_UPGRADES[change]).outcome.name)
