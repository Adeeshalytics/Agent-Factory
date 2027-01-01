"""The command line."""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from typer.core import TyperGroup
from typer.exceptions import TyperException

from forge.apply.agent import AgentError, RunningAgent
from forge.apply.compose import Compose
from forge.apply.helm import Helm
from forge.apply.images import DeployError, Images, Published
from forge.apply.signin import from_environment
from forge.apply.upgrade import ApplyError, NewPlanNeeded, SavedPlan, apply, findings_of, locked
from forge.behaviour.record import copy_case
from forge.behaviour.run import RunError, run_new, run_old
from forge.behaviour.scenarios import FOLDER, load_scenarios, read_scenarios
from forge.behaviour.score import failures, judge, settle, why
from forge.generate.build import GenerateError, generate
from forge.generate.contracts import fetch, fetch_card, fetch_features
from forge.lock.release import (
    LockError,
    Release,
    current,
    earlier,
    lock_path,
    numbers,
    read_lock,
    write_lock,
)
from forge.plan.check import Plan, compare
from forge.plan.findings import Verdict
from forge.plan.text import describe, fits_beside, places
from forge.publish import PublishError, publish
from forge.review import LABEL, review, to_markdown, worst
from forge.spec.load import SpecError, load_spec
from forge.spec.models import AgentStep
from runtime.service.audit import BrokenChain, Chain
from runtime.tools import cause

FAILED, BLOCKED, WARNINGS = 1, 2, 3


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
    _save(spec.parent / "tools" / f"{server}.json", listed)


@app.command(name="fetch-card")
def fetch_card_command(
    spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")],
    card: Annotated[str, typer.Argument(help="Name of the other agent in agent.yaml")],
    url: Annotated[str, typer.Argument(help="Address of the other agent")],
) -> None:
    """Save what another agent takes and returns, for generate to build from."""
    try:
        normal = load_spec(spec)
        asked = {step.card for step in normal.steps.values() if isinstance(step, AgentStep)}
        if card not in asked:
            raise ValueError(f'no step in {spec} asks an agent called "{card}"')
        found = fetch_card(url)
        if found["name"] != card:
            raise ValueError(f'the agent at {url} is called "{found["name"]}", not "{card}"')
    except (SpecError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    _save(spec.parent / "cards" / f"{card}.json", found)


@app.command(name="fetch-features")
def fetch_features_command(
    spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")],
    url: Annotated[str, typer.Argument(help="Address of the context store")],
) -> None:
    """Save what the features of a context store mean, for generate to build from."""
    try:
        if not load_spec(spec).context.features:
            raise ValueError(f"{spec} uses no features")
        found = fetch_features(url)
    except (SpecError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    except Exception as error:
        typer.echo(f"cannot list the features at {url}: {error}", err=True)
        raise typer.Exit(FAILED) from None
    _save(spec.parent / "features.json", found)


def _save(path: Path, contract: dict[str, Any]) -> None:
    path.parent.mkdir(exist_ok=True)
    text = json.dumps(contract, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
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
    side_by_side: Annotated[
        bool,
        typer.Option("--side-by-side", help="Keep the old release until its cases are finished"),
    ] = False,
    kubernetes: Annotated[
        bool, typer.Option("--kubernetes", help="The agent runs where kubernetes.yaml says")
    ] = False,
    no_scenarios: Annotated[
        bool, typer.Option("--no-scenarios", help="Do not test how the agent behaves")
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
            if _host(spec, release, kubernetes).is_deployed():
                agent = RunningAgent(url, from_environment())
                old, everywhere = agent.current(), agent.waiting()
                waiting = everywhere.get(old.spec.version, {}) if old else None
        else:
            old = read_lock(from_) if from_ else earlier(spec.parent, release)
        plan = judged = compare(old, release, waiting, side_by_side) if old else None
        if judged and judged.needs_a_look and not judged.is_blocked and not no_scenarios:
            judged = _test(spec, judged, _host(spec, release, kubernetes))
    except (
        SpecError, GenerateError, LockError, AgentError, DeployError, RunError, ValueError
    ) as error:  # fmt: skip
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    if plan is None or judged is None:
        typer.echo(f"{release.title} is the first release: there is nothing to compare with")
    else:
        _show(judged, waiting)
        if judged.is_blocked:
            if fits_beside(plan, waiting):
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
            needs_a_look=judged is not None and judged.needs_a_look,
            side_by_side=side_by_side,
            kubernetes=kubernetes,
        ).write(out)
        typer.echo(f"\nSaved in {out}. Nothing has changed yet: run forge apply {out}")
    if judged and judged.needs_a_look and not accept_warnings:
        raise typer.Exit(WARNINGS)


@app.command(name="review")
def review_command(
    base: Annotated[str, typer.Argument(help="Branch or commit that this one goes into")],
    agents: Annotated[str, typer.Option(help="Folder that holds the agents")] = "agents",
    registry: Annotated[
        str, typer.Option(help="Where forge publish put the old releases, to compare answers")
    ] = "",
    side_by_side: Annotated[
        bool,
        typer.Option("--side-by-side", help=f"Both releases will run, as the label {LABEL} says"),
    ] = False,
    out: Annotated[Path | None, typer.Option(help="Write the result here as Markdown")] = None,
    accept_warnings: Annotated[
        bool, typer.Option("--accept-warnings", help="Exit with 0 if there are only warnings")
    ] = False,
) -> None:
    """Compare every agent with its last release on another branch. Exits like forge plan."""
    images = Published(registry)
    try:
        found = review(
            Path(), agents, base, side_by_side, lambda spec, plan: _test(spec, plan, images)
        )
    except (SpecError, LockError, RunError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    text = to_markdown(found)
    typer.echo(text)
    if out:
        out.write_text(text, encoding="utf-8", newline="\n")
    verdict = worst(found)
    if verdict == "BLOCKED":
        raise typer.Exit(BLOCKED)
    if verdict == "WARNINGS" and not accept_warnings:
        raise typer.Exit(WARNINGS)


@app.command(name="apply")
def apply_command(
    plan: Annotated[Path, typer.Argument(help="Plan saved by forge plan --out")],
    accept_warnings: Annotated[
        bool, typer.Option("--accept-warnings", help="Apply a plan that has warnings")
    ] = False,
) -> None:
    """Switch to the new release, or stay with the running one if anything goes wrong."""
    try:
        saved = SavedPlan.read(plan)
        if saved.needs_a_look and not accept_warnings:
            typer.echo("the plan has warnings: look at them, then add --accept-warnings", err=True)
            raise typer.Exit(WARNINGS)
        spec = Path(saved.spec)
        new = locked(spec)
        deployer = _host(spec, new, saved.kubernetes)
        apply(saved, new, RunningAgent(saved.url, from_environment()), deployer, typer.echo)
    except NewPlanNeeded as error:
        typer.echo(f"{error}: run forge plan again", err=True)
        raise typer.Exit(BLOCKED) from None
    except (
        SpecError, GenerateError, LockError, AgentError, DeployError, ApplyError
    ) as error:  # fmt: skip
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None


@app.command(name="publish")
def publish_command(
    registry: Annotated[str, typer.Option(help="Registry to push to, such as ghcr.io/somebody")],
    out: Annotated[Path, typer.Option(help="New folder for the files of the release")],
    tag: Annotated[
        str | None, typer.Option(help="Git tag of the release, which has to fit the version")
    ] = None,
    agents: Annotated[Path, typer.Option(help="Folder that holds the agents")] = Path("agents"),
    key: Annotated[
        Path | None,
        typer.Option(help="Private cosign key. GitHub Actions needs none: its name is signed"),
    ] = None,
) -> None:
    """Build, scan, sign and push the images of all locked agents, the router and the charts."""
    try:
        publish(agents, registry, out, tag, key, typer.echo)
    except (SpecError, GenerateError, LockError, DeployError, PublishError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None


@app.command()
def status(
    url: Annotated[str, typer.Argument(help="Address of the running agent")],
) -> None:
    """Show the releases of a running agent and where their cases wait."""
    try:
        agent = RunningAgent(url, from_environment())
        states, waiting = agent.states(), agent.waiting()
    except AgentError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    for version in sorted(states, key=numbers):
        if states[version] in ("open", "closed", "draining"):
            typer.echo(f"{version:<10}{states[version]:<10}{places(waiting.get(version, {}))}")


@app.command()
def audit(
    url: Annotated[str, typer.Argument(help="Address of the running agent")],
    case: Annotated[str | None, typer.Option(help="Show the events of this case")] = None,
    expect: Annotated[
        str | None,
        typer.Option(help="What an earlier run printed as its end. It has to be in the log still"),
    ] = None,
) -> None:
    """Check that nobody has changed the audit log. Exits with 2 if somebody has."""
    chain, is_there = Chain(), expect is None
    try:
        agent = RunningAgent(url, from_environment())
        for page in agent.audit():
            for event in page:
                chain.follow([event])
                is_there = is_there or expect == f"{chain.number}:{chain.hash}"
        if not is_there:
            raise BrokenChain(f"the log no longer has the event {expect}")
        shown = [json.loads(e["event"]) for page in agent.audit(case) for e in page] if case else []
    except AgentError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    except BrokenChain as error:
        typer.echo(f"BROKEN: {error}", err=True)
        raise typer.Exit(BLOCKED) from None
    for event in shown:
        known = {"number", "agent", "at", "kind", "case"}
        more = ", ".join(f"{name} {value}" for name, value in event.items() if name not in known)
        typer.echo(f"{event['at']}  {event['kind']:<18}{more}")
    typer.echo(f"{chain.number} events, unbroken. Keep this end somewhere else:")
    typer.echo(f"{chain.number}:{chain.hash}")


@app.command(name="test")
def test_command(spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")]) -> None:
    """Run the scenarios. Exits with 2 if a critical one fails, 3 if only others do."""
    try:
        release = current(spec)
        scenarios = load_scenarios(spec.parent, release)
        if not scenarios:
            raise RunError(f"there are no scenarios in {spec.parent / FOLDER}")
        scores = run_new(spec, scenarios, release.spec.behaviour.runs)
    except (SpecError, GenerateError, RunError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    failed = [scenario for scenario in scenarios if failures(scores[scenario.name])]
    for scenario in failed:
        runs = scores[scenario.name]
        kind = "CRITICAL" if scenario.critical else "FAILED"
        typer.echo(f"{kind:<11}{scenario.name}: {failures(runs)} of {len(runs)} runs, {why(runs)}")
    model = release.spec.model
    typer.echo(
        f"{len(scenarios) - len(failed)} of {len(scenarios)} scenarios pass in every one of "
        f"{release.spec.behaviour.runs} runs with {model.provider} {model.name}"
    )
    if failed:
        raise typer.Exit(BLOCKED if any(scenario.critical for scenario in failed) else WARNINGS)


@app.command()
def add_scenario(
    spec: Annotated[Path, typer.Argument(help="Path to agent.yaml")],
    case: Annotated[str, typer.Argument(help="Id of the case that went wrong")],
    url: Annotated[str, typer.Option(help="Address of the running agent")],
    name: Annotated[str | None, typer.Option(help="Name of the scenario")] = None,
    critical: Annotated[
        bool, typer.Option("--critical", help="Block every upgrade that fails it")
    ] = False,
    keep: Annotated[
        list[str] | None,
        typer.Option(help="Field whose text is needed and holds nothing personal. Repeatable"),
    ] = None,
) -> None:
    """Turn a case of the running agent into a scenario, and ask what should have happened."""
    name = name or f"case-{case[:8]}"
    path = spec.parent / FOLDER / f"{name}.yaml"
    try:
        release = current(spec)
        taken = {scenario.name for scenario in load_scenarios(spec.parent, release)}
        if path.exists() or name in taken:
            raise RunError(f'there is already a scenario "{name}"')
        copy = copy_case(*RunningAgent(url, from_environment()).record(case), keep or [])
        for field in copy.judged:
            allowed = ", ".join(map(str, release.spec.state[field].values or ["any value"]))
            copy.expect_value(field, typer.prompt(f"What should {field} be? ({allowed})"))
        answers = typer.prompt("What do people answer, in order?", " ".join(copy.answers))
        copy.answers = answers.split()
        copy.asks = typer.confirm("Must a person be asked?", copy.asks)
        for tool in copy.writes:
            copy.expect_call(tool, typer.confirm(f"Must it call {tool}?"))
        path.parent.mkdir(exist_ok=True)
        path.write_text(copy.to_text(name, critical), encoding="utf-8", newline="\n")
        try:
            [scenario] = read_scenarios(path, release)
        except SpecError:
            path.unlink()
            raise
        runs = run_new(spec, [scenario], release.spec.behaviour.runs, all_may_fail=True)[name]
    except (SpecError, GenerateError, LockError, AgentError, RunError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(FAILED) from None
    typer.echo(f"wrote {path}")
    for note in copy.notes:
        typer.echo(f"note: {note}")
    typer.echo("note: numbers are kept as they are, so read the file before you commit it")
    failed = failures(runs)
    typer.echo(f"it fails now: {why(runs)}" if failed else "it passes with the agent as it is now")


def _host(spec: Path, release: Release, kubernetes: bool) -> Compose | Helm:
    return (Helm if kubernetes else Compose)(spec.parent, release.spec.name)


def _test(spec: Path, plan: Plan, images: Images) -> Plan:
    """Run the scenarios on both releases, and let them decide what the rules could not."""
    scenarios = load_scenarios(spec.parent, plan.new)
    if not scenarios:
        return plan
    limits = plan.new.spec.behaviour
    typer.echo(f"testing {len(scenarios)} scenarios, {limits.runs} times on each release", err=True)
    with ThreadPoolExecutor(2) as both:
        before = both.submit(run_old, plan.old, images, scenarios, limits.runs)
        after = both.submit(run_new, spec, scenarios, limits.runs)
        return settle(plan, judge(scenarios, before.result(), after.result(), limits))


def _show(plan: Plan, waiting: dict[str, int] | None = None) -> None:
    typer.echo(f"{plan.old.title} -> {plan.new.spec.version}")
    if waiting is not None:
        typer.echo(f"Waiting cases: {places(waiting)}")
    typer.echo(f"\n{describe(plan)}")
