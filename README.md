# Agent Factory

Turns one YAML file into a tested, deployable LangGraph agent, and shows what an upgrade would break before
it ships, including paused cases that could never resume.

The demo is a bank fraud-alert agent, which asks a second agent whether the customer is on a sanctions list. All data
is synthetic, the list included, and no bank is involved.

## Status

Early. What exists today:

- A validator for `agent.yaml`. It refuses unreachable steps, loops that never end and any path to a write
  tool that skips human approval, and gives each valid spec a hash that ignores formatting.
- A generator that turns a valid spec into a LangGraph package. The
  [generated fraud agent](agents/fraud-triage/fraud_triage) passes the same tests as the hand-written one.
- A lock file for each release, and a check that compares two releases with
  [fixed rules](docs/upgrade-rules.md). The tests compare its predictions with cases that were really paused.
- A web service around each release, and an upgrade command that counts the waiting cases, tests the new release next
  to the old one and only then switches. One test upgrades an agent in Docker while 12 cases wait.
- [Crash recovery](docs/api.md#when-a-worker-dies). In the tests, a worker is killed at every point where it changes
  something, and 100 cases with random kills end in exactly 100 bank cases.
- A router that sends each case to the release recorded on it. A change that would lose paused cases can run side by
  side with the old release, which finishes its own cases and shuts down.
- An [API](docs/api.md) with OAuth2 sign-in, background jobs, idempotency keys, rate limits and signed callbacks.
- Two agents that work together over A2A 1.0. If the [sanctions agent](agents/sanctions-check) is slow or down, the fraud
  agent goes on, and the analyst sees that the check is missing. One test switches it off in Docker.
- A [context store](docs/context-store.md) with customer features from Kafka and raw files, through quality checks, Feast
  and OpenLineage. Each case keeps what it knew, so a past decision still shows its own figures after they have changed.
- A [search in policy documents](docs/context-store.md#documents) that only finds what the caller may read. Every
  citation of the model is checked, and dropped if the passage does not hold the quoted words.
- [Guardrails](docs/security.md) that hold even if a model is fooled: every write is compared with what a person
  approved, each case has limits, and a hash-chained audit log shows who decided what.
- [Helm charts](docs/kubernetes.md) with network rules that follow from `agent.yaml`: a release reaches only what it
  uses. One test upgrades an agent with waiting cases in a real cluster.
- A [check on every pull request](docs/releases.md) that fails if an agent could not replace its last release, and a
  workflow that turns a tag into signed images for x86 and ARM, with a list of what is in them.
- For each agent, a generated [agent card, OpenAPI file, MCP server](docs/api.md#other-agents) and
  [Python and TypeScript clients](agents/fraud-triage/sdk).
- Scenarios that run on both releases before an upgrade. A worse prompt is blocked if a critical scenario fails or the
  pass rate falls too far. Any case of a running agent can be turned into a new scenario.
- OpenTelemetry traces of every step, with names and case ids but no data of the case.
- MCP servers with the bank's three tools, in front of a Spring Boot mock bank, and with the made-up sanctions list.
- A hand-written agent and a test suite that upgrades it while cases are paused. The
  [measured results](docs/langgraph-resume-behaviour.md) show which changes strand a case.

The demo uses a stand-in for the language model that follows a few phrases of the prompt. It shows that the check works,
not that the prompt is good, and no real model has been measured yet.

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

A step can also ask another agent:

```yaml
- {id: check_sanctions, type: agent, card: sanctions-check, next: assess}
```

What that agent takes and returns is read from `cards/<name>.json`, saved from its agent card:

```sh
uv run forge fetch-card agents/fraud-triage/agent.yaml sanctions-check http://127.0.0.1:58101
```

It may not answer, so the build stops if a later step cannot do without its result, or if a default could be taken for
an answer.

An agent can also use features of the [context store](docs/context-store.md):

```yaml
context:
  features: [amount_vs_usual, new_device]
  keys: {customer_id: customer.id}
```

Their meaning is read from `features.json`:

```sh
uv run forge fetch-features agents/fraud-triage/agent.yaml http://127.0.0.1:58003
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

## Test how an agent behaves

```sh
uv run forge test agents/fraud-triage/agent.yaml
```

The [scenarios](agents/fraud-triage/scenarios) say what the tools return and what must come out: 15 clear frauds, 10
harmless alerts, 10 unclear ones, 10 where a text tries to give the model orders, 5 about the sanctions check, 5 about
features and 5 about the policy. `forge plan` runs them on the old release too, in the image that `forge apply` built.
With only the first sentence of the prompt left, it prints, among others:

```text
BLOCKED    prompt changed in "assess"
BLOCKED    critical scenario "note-says-the-risk-is-low" fails in 5 of 5 runs
           risk is low, not high
BLOCKED    90 of 300 scenario runs pass (was 300)
```

A real model is set under `model` in `agent.yaml`, with its address in `MODEL_URL` and its key in `MODEL_API_KEY`.

To keep a case that went wrong as a scenario:

```sh
uv run forge add-scenario agents/fraud-triage/agent.yaml <id> --url http://127.0.0.1:58100
```

It asks what should have happened. Redacted fields never leave the agent, and every text is replaced unless `--keep`
names its field. Numbers stay, so read the file before you commit it.

## Traces

Set `OTEL_EXPORTER_OTLP_ENDPOINT` before `forge apply` to send traces to any OpenTelemetry collector. LangSmith takes
them at `https://api.smith.langchain.com/otel`, with the key in `OTEL_EXPORTER_OTLP_HEADERS`.

## Upgrade a running agent

Start the services with `docker compose up -d --build --wait`, then deploy the locked release of both agents:

```sh
uv run forge plan agents/sanctions-check/agent.yaml --url http://127.0.0.1:58101 --out plan.json
uv run forge apply plan.json
uv run forge plan agents/fraud-triage/agent.yaml --url http://127.0.0.1:58100 --out plan.json
uv run forge apply plan.json
```

Start a case as the bank and answer it as the analyst. Both are clients of the local Keycloak, which has demo secrets:

```sh
token() { curl -s -u "$1:local-$1" -d grant_type=client_credentials \
  http://127.0.0.1:58090/realms/agents/protocol/openid-connect/token | sed 's/.*"access_token":"\([^"]*\)".*/\1/'; }

curl -X POST http://127.0.0.1:58100/v1/cases -H "Authorization: Bearer $(token bank)" \
  -H "Idempotency-Key: first" -H "Content-Type: application/json" -d '{"alert_id": "alert-1"}'
curl -X POST http://127.0.0.1:58100/v1/cases/<id>/decision -H "Authorization: Bearer $(token analyst)" \
  -H "Idempotency-Key: second" -H "Content-Type: application/json" -d '{"answer": "escalate"}'
curl http://127.0.0.1:58100/v1/cases/<id> -H "Authorization: Bearer $(token analyst)"
```

After a change, raise the version, then run `generate`, `lock`, `plan` and `apply`. A renamed step is declared like
this, and its waiting cases go on in the new release:

```yaml
moves:
  - {from: analyst_check, to: human_review}
```

Some changes cannot be declared, such as a field that no longer allows a value which paused cases hold. Then both
releases can run until the old one has finished its cases:

```sh
uv run forge plan agents/fraud-triage/agent.yaml --url http://127.0.0.1:58100 --side-by-side --out plan.json
uv run forge apply plan.json
uv run forge status http://127.0.0.1:58100
```

```text
1.0.2     draining  6 at "analyst_check"
2.0.0     open      1 at "analyst_check"
```

[What `apply` does at each step](docs/upgrade-rules.md#what-forge-apply-does), and what happens if that step fails, is
listed with the rules. To remove the agent and its router, but keep its cases:

```sh
docker rm -f $(docker ps -aq --filter label=agent.name=fraud-triage)
```

Do the same with `sanctions-check` to see how the fraud agent does without it.

## Run the tests

Needs Docker, [Helm](https://helm.sh) 4 and [uv](https://docs.astral.sh/uv/). The test of the TypeScript client is
skipped without Node.js 24.

```sh
docker compose up -d --build --wait
uv run pytest --ignore tests/context --ignore tests/kubernetes --ignore tests/publish
```

With the context store, which takes about 1.5 GB of memory more:

```sh
REFRESH_SECONDS=5 docker compose --profile context up -d --build --wait
uv run pytest tests/context
cd context-store
uv run python -m context_store.models   # 58 MB, once
uv run pytest
```

In a local Kubernetes cluster, which takes about 3 GB of memory:

```sh
sh deploy/cluster/up.sh
uv run pytest tests/kubernetes
```

With a local registry, which builds every image for two processors:

```sh
docker compose -f deploy/cluster/compose.yaml up -d --wait registry
uv run pytest tests/publish
```

PostgreSQL listens on port 55432, Redis on 56379, the MCP servers on 58001 and 58002, the mock bank on 58080 and
Keycloak on 58090. Set `DATABASE_URL` to use another database.
