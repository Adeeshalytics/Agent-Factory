"""Rules for everything that is not a step, a field or a tool."""

from collections.abc import Iterator
from fractions import Fraction

from forge.generate.bind import bind
from forge.plan.findings import Finding, behaviour, breaking, safe, warning
from forge.plan.upgrade import Upgrade
from forge.spec.models import LlmStep
from runtime.results import result_fields

SECONDS = {"second": 1, "minute": 60, "hour": 3600}


def setting_rules(up: Upgrade) -> Iterator[Finding]:
    yield from _model(up)
    yield from _guardrails(up)
    yield from _behaviour(up)
    yield from _api(up)
    yield from _results(up)
    yield from _context(up)
    yield from _code(up)


def _model(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec.model, up.new.spec.model
    if (old.provider, old.name) != (new.provider, new.name):
        names = f"{old.provider} {old.name} to {new.provider} {new.name}"
        yield behaviour(f"model changed from {names}")
    if old.temperature != new.temperature:
        yield behaviour(f"temperature changed from {old.temperature:g} to {new.temperature:g}")


def _guardrails(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec.guardrails, up.new.spec.guardrails
    for name in ("max_steps", "max_tokens", "max_seconds"):
        before, after = getattr(old, name), getattr(new, name)
        if after < before:
            yield warning(f"{name} lowered from {before} to {after}", "a long case may now stop")
        elif after > before:
            yield safe(f"{name} raised from {before} to {after}")
    for name in sorted(set(old.redact) - set(new.redact)):
        yield warning(f'"{name}" is no longer redacted', "the model will now see it")
    for name in sorted(set(new.redact) - set(old.redact)):
        yield behaviour(f'"{name}" is now redacted, so the model no longer sees it')


def _behaviour(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec.behaviour, up.new.spec.behaviour
    if new.max_drop > old.max_drop:
        message = f"the pass rate may now fall by {new.max_drop:g} points, not {old.max_drop:g}"
        yield warning(message, "a worse release can pass the behaviour check")
    if new.runs < old.runs:
        message = f"each scenario now runs {new.runs} times, not {old.runs}"
        yield warning(message, "an answer that is only sometimes wrong is easier to miss")


def _api(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec.api, up.new.spec.api
    for name in ("start", "approve"):
        before, after = getattr(old.scopes, name), getattr(new.scopes, name)
        if before != after:
            message = f'the API scope to {name} a case changed from "{before}" to "{after}"'
            yield breaking(message, "callers with the old scope would be refused")
    before, after = _rate(old.rate_limit), _rate(new.rate_limit)
    text = f"from {old.rate_limit} to {new.rate_limit}"
    if after < before:
        yield warning(f"the API rate limit fell {text}", "busy callers may be refused")
    elif old.rate_limit != new.rate_limit:
        yield safe(f"the API rate limit changed {text}")


def _results(up: Upgrade) -> Iterator[Finding]:
    old, new = (set(result_fields(r.model_dump(mode="json"))) for r in (up.old, up.new))
    for name in sorted(old - new):
        message = f'callers no longer get the result "{name}"'
        yield breaking(message, "other systems and agents may need it")
    always, still = (bind(r.spec, r.contracts).at_end for r in (up.old, up.new))
    for name in sorted((always - still) & old & new):
        message = f'the result "{name}" of a finished case may now be missing'
        yield breaking(message, "other systems and agents may need it")
    if up.old.spec.description != up.new.spec.description:
        yield safe("the description of the agent changed")


def _rate(limit: str) -> Fraction:
    count, period = limit.split("/")
    return Fraction(int(count), SECONDS[period])


def _context(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec.context, up.new.spec.context
    steps = [name for name, step in up.new.spec.steps.items() if isinstance(step, LlmStep)]
    readers = f"read by {', '.join(sorted(steps)) or 'no step'}"
    for name in sorted(set(old.features) - set(new.features)):
        yield warning(f'feature "{name}" removed', readers)
    for name in sorted(set(new.features) - set(old.features)):
        yield behaviour(f'new feature "{name}"', readers, adds=True)
    for name in sorted(set(old.features) & set(new.features)):
        if up.old.features.get(name) != up.new.features.get(name):
            yield warning(f'the definition of feature "{name}" changed', readers)
    if old.keys != new.keys and old.features and new.features:
        yield behaviour("features are looked up by something else", readers)
    if old.documents != new.documents:
        is_new = old.documents is None
        change = "added" if is_new else "changed" if new.documents else "removed"
        yield behaviour(f"the document search was {change}", readers, adds=is_new)


def _code(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.code, up.new.code
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) == new.get(name):
            continue
        if name in ("generator", "runtime"):
            yield behaviour(f"the {name} changed", "every step may work differently")
        else:
            change = "changed" if name in old and name in new else "added or removed"
            yield behaviour(f"your own code {change}: {name}")
    for name in sorted(up.old.packages.keys() | up.new.packages.keys()):
        before, after = up.old.packages.get(name, "none"), up.new.packages.get(name, "none")
        if before != after:
            reason = "run the resume tests, because saved cases are read by this version"
            yield warning(f"{name} changed from {before} to {after}", reason)
