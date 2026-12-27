# Agent Factory

Turns one YAML file into a tested, deployable LangGraph agent, and shows what an upgrade would break before
it ships, including paused cases that could never resume.

The demo is a bank fraud-alert agent. All data is synthetic and no bank is involved.

## Status

Early. What exists today:

- A validator for `agent.yaml`. It refuses unreachable steps, loops that never end and any path to a write
  tool that skips human approval, and gives each valid spec a hash that ignores formatting.
- A hand-written agent and a test suite that upgrades it while cases are paused. The
  [measured results](docs/langgraph-resume-behaviour.md) show which changes strand a case.

The generator and the upgrade check are not built yet.

## Check a spec

```sh
uv run forge validate agents/fraud-triage/agent.yaml
```

Problems are listed with their line numbers, and the exit code is 1.

## Run the tests

Needs Docker and [uv](https://docs.astral.sh/uv/).

```sh
docker compose up -d --wait
uv run pytest
```

PostgreSQL listens on port 55432. Set `DATABASE_URL` to use another database.
