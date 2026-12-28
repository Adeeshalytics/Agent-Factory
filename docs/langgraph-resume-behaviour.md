# What a paused case does after an upgrade

Measured on LangGraph 1.3.6 with PostgreSQL checkpoints. A case pauses for the analyst on release 1, then
release 2 receives the answer. The tests in `tests/resume` assert every row.

## Steps

| Change in release 2 | Result |
| --- | --- |
| Paused step renamed | **Stranded, no error** |
| Paused step removed | **Stranded, no error** |
| Paused step registered under old and new names | Completes |
| Step the case has already passed renamed | Completes |
| Step still ahead of the case renamed | Completes |
| Edge rerouted after the paused step | Completes |

## State fields

| Change in release 2 | `TypedDict` state | Pydantic state |
| --- | --- | --- |
| Field removed, nothing reads it | Completes | Completes |
| Field removed, a later step reads it | `KeyError` | `KeyError` |
| Field renamed | `KeyError` | **Finishes with the value missing** |
| Field type narrowed | **Finishes with a value the new type forbids** | `ValidationError` |
| Optional field added | Completes | Completes |
| Required field added, a step reads it | `KeyError` | `ValidationError` |
| Required field added, nothing reads it | Completes | `ValidationError` |

The renamed Pydantic field has a default of `None`, which is what hides the loss.

## Wrong answers

A step that checks the analyst's answer after `interrupt()` returns is too late. LangGraph has already saved the
answer and replays it on every resume, so the correct one never arrives. Passing `response_schema` to `interrupt()`
refuses a wrong answer before it is saved, and the case keeps waiting. `tests/agents` asserts this.

## Consequences

- A stranded case raises nothing, and the new release reports it as finished. Only the old release still
  sees it as paused, so paused cases have to be listed before the switch.
- A case stranded by a rename is intact. The old release can still finish it.
- A removed field is erased from the case's current state once the new release saves progress. Going back to
  the old release does not bring the value back.
