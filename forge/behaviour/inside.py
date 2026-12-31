"""Runs scenarios inside one release of an agent, and reports what happened without judging it.

It is handed as text to the Python of that release, which may be years old. So it imports nothing
from forge, and uses only what every release has had.
"""

import importlib
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from runtime.models import FakeModel


class Recorded:
    """Stands in for every tool server. Nothing leaves the process."""

    def __init__(self, results: dict[str, Any]) -> None:
        self._results = {name: r if isinstance(r, list) else [r] for name, r in results.items()}
        self.calls: list[str] = []

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        earlier = self.calls.count(tool)
        self.calls.append(tool)
        if tool in ("read_context", "search_documents") and tool not in self._results:
            return {}  # The context store knows nothing about this.
        if not self._results.get(tool):
            raise LookupError(f'the scenario has no result for the tool "{tool}"')
        return self._results[tool][min(earlier, len(self._results[tool]) - 1)]


def main(package: str, job: dict[str, Any]) -> list[list[dict[str, Any]]]:
    graph = importlib.import_module(f"{package}.graph")
    tools = importlib.import_module(f"{package}.tools")
    settings = importlib.import_module(f"{package}.settings").MODEL
    model: Any
    if settings.provider == "fake":
        model = FakeModel(importlib.import_module(f"{package}.extensions.fake_model").ANSWERS)
    else:
        model = settings.connect(job["model_url"], job["model_key"])

    def run(scenario: dict[str, Any]) -> dict[str, Any]:
        server = Recorded(scenario["tools"])
        servers: Any = defaultdict(lambda: server)
        agent = graph.build_graph(tools.McpTools(servers), model, InMemorySaver())
        config: Any = {"configurable": {"thread_id": "1"}, "recursion_limit": 100}
        asked, error = 0, None
        try:
            steps: list[Any] = [
                scenario["given"],
                *(Command(resume=a) for a in scenario["answers"]),
            ]
            for given in steps:
                if asked and not agent.get_state(config).next:
                    break
                agent.invoke(given, config)
                asked += bool(agent.get_state(config).interrupts)
        except Exception as failure:
            error = f"{type(failure).__name__}: {failure}"
        state = agent.get_state(config)
        return {
            "values": state.values,
            "calls": server.calls,
            "asked": bool(asked),
            "finished": not state.next,
            "error": error,
        }

    def repeat(scenario: dict[str, Any]) -> list[dict[str, Any]]:
        return [run(scenario) for _ in range(job["runs"])]

    with ThreadPoolExecutor(4) as many:
        return list(many.map(repeat, job["scenarios"]))


if __name__ == "__main__":
    # The agent's own code may print.
    out, sys.stdout = sys.stdout, sys.stderr
    done = main(sys.argv[1], json.loads(sys.stdin.buffer.read()))
    out.write(json.dumps(done, default=str))
