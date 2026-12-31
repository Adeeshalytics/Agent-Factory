"""Rules that need the whole spec: names, references and the shape of the graph."""

from collections import deque
from collections.abc import Collection, Iterable, Iterator
from difflib import get_close_matches

from forge.spec.models import END, AgentSpec, ApprovalStep, CodeStep, LlmStep, ToolsStep, targets
from forge.spec.source import Issue, Path
from runtime.context import PLACE

Graph = dict[str, list[str]]


def check(spec: AgentSpec) -> list[Issue]:
    issues = [*_names(spec), *_references(spec)]
    # A graph with missing or doubled names would only repeat the same mistakes.
    return issues or [*_graph(spec), *_approvals(spec)]


def _names(spec: AgentSpec) -> Iterator[Issue]:
    def repeats(kind: str, items: Iterable[tuple[Path, str]]) -> Iterator[Issue]:
        seen: set[str] = set()
        for path, name in items:
            if name in seen:
                yield Issue(path, f'{kind} "{name}" is defined twice')
            seen.add(name)

    yield from repeats("step", ((("steps", i), s.id) for i, s in enumerate(spec.steps)))
    yield from repeats("tool", ((("tools", i), t.name) for i, t in enumerate(spec.tools)))
    yield from repeats("move from", ((("moves", i), m.from_) for i, m in enumerate(spec.moves)))
    for index, step in enumerate(spec.steps):
        if step.id == END:
            yield Issue(("steps", index), f'"{END}" marks the end and cannot name a step')

    lists: list[tuple[Path, list[str]]] = [
        (("context", "features"), spec.context.features),
        (("guardrails", "redact"), spec.guardrails.redact),
    ]
    lists += [(("state", name, "values"), f.values or []) for name, f in spec.state.items()]
    for index, step in enumerate(spec.steps):
        if isinstance(step, ToolsStep):
            lists.append((("steps", index, "use"), step.use))
        elif isinstance(step, LlmStep | CodeStep):
            lists.append((("steps", index, "output"), step.output))
    for path, names in lists:
        yield from repeats("entry", (((*path, i), name) for i, name in enumerate(names)))


def _references(spec: AgentSpec) -> Iterator[Issue]:
    steps = {step.id: step for step in spec.steps}
    tools = {tool.name for tool in spec.tools}

    def known(kind: str, path: Path, name: str, names: Collection[str]) -> Iterator[Issue]:
        if name not in names:
            close = get_close_matches(name, names, n=1)
            hint = f'; did you mean "{close[0]}"?' if close else ""
            yield Issue(path, f'there is no {kind} called "{name}"{hint}')

    for index, step in enumerate(spec.steps):
        at: Path = ("steps", index)
        if isinstance(step, ApprovalStep):
            for answer, target in step.routes.items():
                yield from known("step", (*at, "routes", answer), target, [*steps, END])
        else:
            yield from known("step", (*at, "next"), step.next, [*steps, END])
        if isinstance(step, ToolsStep):
            for i, name in enumerate(step.use):
                yield from known("tool", (*at, "use", i), name, tools)
        if isinstance(step, LlmStep | CodeStep | ApprovalStep):
            for i, name in enumerate(step.output):
                yield from known("state field", (*at, "output", i), name, spec.state)
        if isinstance(step, ApprovalStep) and step.output[0] in spec.state:
            yield from _routes(step, spec, at)

    for name, written in spec.context.keys.items():
        at = ("context", "keys", name)
        field, _, rest = written.partition(".")
        yield from known("state field", at, field, spec.state)
        if field in spec.state and spec.state[field].type != ("object" if rest else "string"):
            wanted = "an object" if rest else "a string"
            yield Issue(at, f'"{field}" has to be {wanted}')
    if spec.context.documents and spec.context.documents.query:
        at = ("context", "documents", "query")
        query = spec.context.documents.query
        for place in PLACE.findall(query):
            field, _, rest = place.partition(".")
            yield from known("state field", at, field, spec.state)
            if rest and field in spec.state and spec.state[field].type not in ("object", "array"):
                yield Issue(at, f'"{field}" has to be an object or a list')
        if set(PLACE.sub("", query)) & {"{", "}"}:
            yield Issue(at, 'a "{" or "}" is left over: write {customer.name} for a state field')
    if spec.context.keys and not spec.context.features:
        yield Issue(("context", "keys"), "no feature needs these keys")

    for index, tool in enumerate(spec.tools):
        at = ("tools", index)
        if tool.access == "read":
            if tool.approval is not None:
                yield Issue((*at, "approval"), "only a write tool can have an approval")
        elif tool.approval is None:
            yield Issue(at, f'write tool "{tool.name}" needs an approval: name an approval step')
        elif tool.approval not in steps:
            yield from known("step", (*at, "approval"), tool.approval, steps)
        elif not isinstance(steps[tool.approval], ApprovalStep):
            yield Issue((*at, "approval"), f'"{tool.approval}" is not an approval step')

    for index, move in enumerate(spec.moves):
        yield from known("step", ("moves", index, "to"), move.to, steps)
        if move.from_ in steps or move.from_ == END:
            yield Issue(("moves", index, "from"), f'"{move.from_}" is still in use')


def _routes(step: ApprovalStep, spec: AgentSpec, at: Path) -> Iterator[Issue]:
    name = step.output[0]
    values = spec.state[name].values
    if values is None:
        yield Issue((*at, "output", 0), f'an approval must set an enum, and "{name}" is not one')
        return
    for value in values:
        if value not in step.routes:
            yield Issue((*at, "routes"), f'no route for the answer "{value}"')
    for answer in step.routes:
        if answer not in values:
            yield Issue((*at, "routes", answer), f'"{answer}" is not a value of "{name}"')


def _graph(spec: AgentSpec) -> Iterator[Issue]:
    graph = {step.id: targets(step) for step in spec.steps}
    index = {step.id: i for i, step in enumerate(spec.steps)}
    reached = _reachable(graph, spec.steps[0].id)
    for name in graph:
        if name not in reached:
            yield Issue(("steps", index[name]), f'step "{name}" is never reached')

    if (shortest := _shortest(graph, spec.steps[0].id)) > spec.guardrails.max_steps:
        at = ("guardrails", "max_steps")
        yield Issue(at, f"no case can finish: the shortest way takes {shortest} steps")

    stuck = [name for name in graph if name in reached and END not in _reachable(graph, name)]
    if stuck:
        names = ", ".join(f'"{name}"' for name in stuck)
        yield Issue(("steps", index[stuck[0]]), f"these steps can never reach the end: {names}")


def _approvals(spec: AgentSpec) -> Iterator[Issue]:
    """No write without a person agreeing to it first, on every path and every time round."""
    graph = {step.id: targets(step) for step in spec.steps}
    index = {step.id: i for i, step in enumerate(spec.steps)}
    start = spec.steps[0].id
    for tool in spec.tools:
        if tool.approval is None:
            continue
        gate = tool.approval
        writers = [s.id for s in spec.steps if isinstance(s, ToolsStep) and tool.name in s.use]
        ungated = {name: after for name, after in graph.items() if name != gate}
        for writer in writers:
            if path := _path(ungated, start, {writer}):
                yield Issue(
                    ("steps", index[writer]),
                    f'"{writer}" can call "{tool.name}" without passing "{gate}": '
                    + " -> ".join(path),
                )
            for after in graph[writer]:
                if path := _path(ungated, after, set(writers)):
                    yield Issue(
                        ("steps", index[path[-1]]),
                        f'"{tool.name}" can be called again without a new approval: '
                        + " -> ".join([writer, *path]),
                    )
        if writers:
            harmless = {name: after for name, after in graph.items() if name not in writers}
            if END not in _reachable(harmless, gate):
                yield Issue(
                    ("steps", index[gate]),
                    f'the analyst cannot refuse "{tool.name}": every answer at "{gate}" calls it',
                )


def _path(graph: Graph, start: str, goals: set[str]) -> list[str] | None:
    """The shortest way from start to any goal, or None."""
    if start not in graph:
        return None
    came_from: dict[str, str | None] = {start: None}
    queue = deque([start])
    while queue:
        name = queue.popleft()
        if name in goals:
            path = [name]
            while (previous := came_from[path[-1]]) is not None:
                path.append(previous)
            return path[::-1]
        for after in graph[name]:
            if after in graph and after not in came_from:
                came_from[after] = name
                queue.append(after)
    return None


def _shortest(graph: Graph, start: str) -> int:
    """How many steps a case needs at least. 0 if it can never finish."""
    ways = [path for name in graph if END in graph[name] and (path := _path(graph, start, {name}))]
    return min(map(len, ways), default=0)


def _reachable(graph: Graph, start: str) -> set[str]:
    seen = {start}
    queue = [start]
    while queue:
        for after in graph.get(queue.pop(), []):
            if after not in seen and (after in graph or after == END):
                seen.add(after)
                queue.append(after)
    return seen
