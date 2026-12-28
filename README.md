# Agent Factory

Turns one YAML file into a tested, deployable LangGraph agent, and shows what an upgrade would break before
it ships, including paused cases that could never resume.

The demo is a bank fraud-alert agent. All data is synthetic and no bank is involved.

## Status

Early. What exists today:

- A validator for `agent.yaml`. It refuses unreachable steps, loops that never end and any path to a write
  tool that skips human approval, and gives each valid spec a hash that ignores formatting.
- A generator that turns a valid spec into a LangGraph package. The
  [generated fraud agent](agents/fraud-triage/fraud_triage) passes the same tests as the hand-written one.
- A lock file for each release, and a check that compares two releases with
  [fixed rules](docs/upgrade-rules.md). The tests compare its predictions with cases that were really paused.
- An MCP server with the bank's three tools, and a Spring Boot mock bank behind it.
- A hand-written agent and a test suite that upgrades it while cases are paused. The
  [measured results](docs/langgraph-resume-behaviour.md) show which changes strand a case.

The upgrade check does not look at live cases or test behaviour yet. The generator refuses `moves`, `context` and
`agent` steps for now, so a rename cannot be declared yet, and the limits under `guardrails` and `api` are not enforced; `redact` is.

## Check a spec

```sh
uv run forge validate agents/fraud-triage/agent.yaml
```

Problems are listed with their line numbers, and the exit code is 1.

## Generate an agent

```sh
uv run forge generate agents/fraud-triage/agent.yaml
```

A tool input takes the state field of the same name, and a result fills it. The build stops if a field may not be
set yet when a tool needs it, if a write tool cannot be retried safely, or if a generated file was edited by hand.
Your own code goes in `extensions/` inside the package.

What the tools take and return is read from `tools/<server>.json`, so a build needs no network. To refresh it from
a running server:

```sh
uv run forge fetch-tools agents/fraud-triage/agent.yaml bank http://127.0.0.1:58001/mcp
```

## Check an upgrade

```sh
uv run forge lock agents/fraud-triage/agent.yaml
```

This records the release in `releases/<version>.lock`. A lock is never overwritten. After a change to the agent,
`plan` compares it with the latest earlier release:

```sh
uv run forge plan agents/fraud-triage/agent.yaml
```

With the approval step renamed and the version raised to 2.0.0, it prints:

```text
fraud-triage 1.0.0 -> 2.0.0

BREAKING   step "analyst_check" renamed to "human_review"
           a case paused there could never resume, and nothing would report it
           fix: declare the rename under moves: {from: analyst_check, to: human_review}

Version needed: MAJOR
Result: BLOCKED
```

## Run the tests

Needs Docker and [uv](https://docs.astral.sh/uv/).

```sh
docker compose up -d --build --wait
uv run pytest
```

PostgreSQL listens on port 55432, the MCP server on 58001 and the mock bank on 58080. Set `DATABASE_URL` to use
another database.
