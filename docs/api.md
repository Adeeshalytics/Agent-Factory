# API of a running agent

Callers use the address of the router, which checks every request before a release sees it.

| Request | Scope | Purpose |
| --- | --- | --- |
| `POST /v1/cases` | start | Start a case |
| `GET /v1/cases/{id}` | start or approve | Status, current step, and the question or the result |
| `GET /v1/cases/{id}/context` | start or approve | What the case knew from the context store at each step |
| `POST /v1/cases/{id}/decision` | approve | Answer the question a case waits at |
| `POST /v1/cases/{id}/retry` | start | Run the step that failed once more |
| `POST /v1/cases/{id}/cancel` | start | Stop a case |
| `GET /admin/cases`, `GET /admin/releases` | admin | What is unfinished, and which releases run |
| `PUT /admin/callbacks/{client}`, `DELETE ...` | admin | Where a client is told about its cases |
| `GET /admin/audit` | admin | The [audit log](security.md#audit-log) |
| `GET /admin/dead-letters`, `POST /admin/dead-letters/{id}/replay` | admin | Failed cases and callbacks |

A `POST` on a case is answered with 202 as soon as its job is saved. The case is `running` until the job is done, then
`paused`, `failed`, `finished` or `cancelled`.

- **Result:** what the model, your code, people, other agents and write tools produced. What read tools returned is left out.
- **Cancel:** a waiting case stops at once. A running one finishes its current step first, so a write is never cut off.

The exact fields are in the OpenAPI file at `/openapi.json`. The clients in `agents/<name>/sdk` are generated from it.
They sign in, repeat a request that got no answer with the same key, and wait for a case:

```python
from fraud_triage_client import Client, SignIn

bank = Client("http://127.0.0.1:58100", SignIn(token_url, "bank", secret))
case = bank.wait(bank.start({"alert_id": "alert-4"})["id"])
```

## Other agents

| Address | Sign-in | Purpose |
| --- | --- | --- |
| `/.well-known/agent-card.json` | No | The [agent card](https://a2a-protocol.org): what the agent does, takes and returns |
| `/a2a` | Yes | A2A 1.0 over JSON-RPC. A task is a case |
| `/mcp` | Yes | MCP with the tools `start_case`, `get_case` and `cancel_case` |

Sign-in, scopes, rate limit and idempotency keys work as above. In A2A the key is the message id.

- **No approving:** a question is shown to other agents, but only `POST /v1/cases/{id}/decision` answers it.
- **Contract:** the card has no field for exact inputs and results. They are in its extension
  `urn:agent-factory:contract:v1`, which `forge fetch-card` needs.
- **Left out:** streaming, push notifications and listing tasks.
- **Address:** behind a proxy that changes the host or ends TLS, set `PUBLIC_URL`, or the card names the wrong one.

An agent that asks another one finds it through `AGENT_SERVERS` and signs in with `OAUTH_TOKEN_URL`, `OAUTH_CLIENT` and
`OAUTH_CLIENT_SECRET`. It tries three times and waits 30 seconds at most, all in all. After that:

- The case goes on with the fields of that agent empty.
- Every later question names the agent under `missing`.
- A task that is still running, or waits for a person, is cancelled.

The same happens if the answer does not match the card, or the other agent's case fails.

## What a case knew

Each time the model is asked, the case first reads its features and searches the documents in the [context
store](context-store.md) at `CONTEXT_STORE_URL`, and keeps a snapshot. Questions and `GET /v1/cases/{id}/context` show
the snapshot, so they stay the same when the store has newer values.

- **Not usable:** a value that is missing, too old or calculated in another way than the release was built for is not
  shown to the model. The snapshot gives the reason under `unusable`, and the old value if there was one.
- **Store away:** after two tries of 3 seconds, the case goes on without features and passages.
- **Documents:** the snapshot has the passages that the client who started the case may read, and the model's citations.
  `citations.dropped` counts those that were not in the passages.
- **After a crash:** a step that runs again replaces its snapshot, so there is one for each answer of the model.
- **Personal data:** snapshots hold figures about the customer. Names under `redact` are
  [left out](security.md#personal-data).

## When a worker dies

Each release runs in two containers (`AGENT_REPLICAS`). A worker holds a job for 30 seconds and keeps renewing that. If
it dies, another one takes the case on from its last checkpoint.

- **A write tool can be called twice** with the same `idempotency_key`, and has to recognise it. The bank does.
- **A worker that was only slow** loses its job as well. It can no longer save anything, so it cannot set the case back.
- **A job that is taken over 10 times** is given up. The case fails with the reason `WorkerLost`, as a dead letter.
- **A 502** means that nobody knows whether the request arrived. Send it again with the same key.

## Sign-in

Any OAuth2 server that signs access tokens with RS256 will do. The scopes to start and approve are set under `api` in
`agent.yaml`, and the one for administrators is `agents.admin`. A client that can only start cases sees its own; those
of others look as if they did not exist.

The router reads `OAUTH_ISSUER`, `OAUTH_AUDIENCE` and `OAUTH_KEYS_URL`. Each agent has an audience of its own, so a
token for one is refused by the other. `forge` signs in with `FORGE_TOKEN_URL`,
`FORGE_CLIENT_ID` and `FORGE_CLIENT_SECRET`. `ADMIN_TOKEN` is only used between the router and the releases; set it to
a secret of your own.

## Repeated requests

Every `POST` under `/v1` needs an `Idempotency-Key`. The same key with the same request gives the first answer again,
for a day. With another request it gives 409. A refused request does not use up its key.

## Rate limit

`rate_limit` counts all requests of a client. Above it, the answer is 429 with `Retry-After`. If Redis is down, requests
pass uncounted.

## Errors

Every error is an [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem with a `code` that does not change and a
`trace_id`.

## Callbacks

A client is told when one of its cases pauses, fails, finishes or is cancelled. The message holds ids and the status, but
no data of the case.

```text
Agent-Signature: t=1798474838,v1=<HMAC-SHA256 of "<t>.<body>" with the secret, in hex>
```

A receiver has to check the signature, refuse a time more than five minutes away, and ignore an event `id` it has seen,
because a message can arrive twice. The mock bank [does all three](../services/mock-bank/src/main/java/bank/Callbacks.java).

A failed delivery is tried again after 5 seconds, 30 seconds, 2 minutes, 10 minutes and an hour, and then becomes a dead
letter. Redirects are not followed.
