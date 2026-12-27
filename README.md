# Agent Factory

Turns one YAML file into a tested, deployable LangGraph agent, and shows what an upgrade would break before
it ships, including paused cases that could never resume.

The demo is a bank fraud-alert agent. All data is synthetic and no bank is involved.

## Status

Early. What exists today is a hand-written agent and a test suite that upgrades it while cases are paused.
The [measured results](docs/langgraph-resume-behaviour.md) show which changes strand a case. The generator
and the upgrade check are not built yet.

## Run the tests

Needs Docker and [uv](https://docs.astral.sh/uv/).

```sh
docker compose up -d --wait
uv run pytest
```

PostgreSQL listens on port 55432. Set `DATABASE_URL` to use another database.
