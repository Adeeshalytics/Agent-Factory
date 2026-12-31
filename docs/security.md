# Security and guardrails

A transaction note, a policy document or another agent can carry text that gives orders. The model is told to treat it
as data, but nothing below relies on the model doing so.

## Writes need an approval

A model only fills the fields under `output` of its step. It cannot choose a tool or the next step. Independent of that,
each write is checked just before it leaves the agent. It goes through only if all of this holds:

- The worker still holds the case.
- A person answered the question that `approval` names for this tool, and the answer leads to the write.
- Every value is the one that person was shown.
- The step may use the tool, and the approval has not been used for another write. A retry with the same key may pass.

Otherwise the case fails with the reason `NotApproved`, and the audit log says why. The API saves who answered, with
what and what they were shown, together with the job that goes on.

The [attack tests](../tests/attacks) use a model that does whatever an attacker wants, and agents whose steps were
joined in the wrong way. [Ten scenarios](../agents/fraud-triage/scenarios/attacks.yaml) check that the model is not
fooled either.

## Limits

```yaml
guardrails:
  max_steps: 20      # in the whole case
  max_tokens: 8000   # of the model, in the whole case
  max_seconds: 300   # of work until the case pauses or ends
```

A case that reaches one fails with `StepLimit`, `TokenLimit` or `TimeLimit`. A retry gets new time, but no more steps or
tokens. A question to the model that is too long is not sent, and its answer is cut off at what is left. A step that
hangs cannot be stopped, but it loses the case and can no longer save anything. A write that was under way may still
arrive, and a retry repeats it with the same key.

## Personal data

Fields under `redact` are removed before the model, snapshots and records. Their values are also masked where another
text repeats them, if they have at least five characters. IBANs and card numbers are masked in every text. Logs show the
kind of an error and where it happened, not what it says. Traces hold names and case ids.

## Audit log

Started, paused and ended cases, answers, writes that were approved or refused, and opened releases are kept in a log
that the database only lets grow. Each entry holds the hash of the one before.

```sh
uv run forge audit http://127.0.0.1:58100 --case <id>
uv run forge audit http://127.0.0.1:58100 --expect <end that an earlier run printed>
```

It exits with 2 if the chain is broken. `GET /admin/audit?after=0` gives the entries, 500 at a time.

## What this does not cover

- **Direct access to a tool server.** The bank's tools need no sign-in. In Kubernetes, [network
  rules](kubernetes.md#network-rules) let in only the releases that use them. In Docker Compose every container can
  reach them.
- **Whoever owns the database** can remove the protection and write the whole log anew. Only an end that was kept
  somewhere else shows that. The check of a write relies on the same database.
- **The person behind a client.** An approval names the client that signed in.
- **Other personal data in free text**, such as a name in a transaction note.
- **Scenario runs** have none of these limits, so a limit that is too low shows only in a running agent.
- **Cases approved before this version** whose write then failed have no saved approval. Cancel them and start anew.
