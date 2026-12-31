# Upgrade rules

`forge plan` compares two releases with fixed rules. No model takes part in the decision. With `--url` it asks the
running agent where cases wait, whether paused or failed. Without it, every approval is assumed to have some.

| Verdict | Meaning |
| --- | --- |
| `BLOCKED` | Not allowed in any version |
| `BREAKING` | A paused case, a caller or the old release would fail |
| `WARNING` | Probably harmless, but a person should look |
| `BEHAVIOUR` | No case is lost, but answers may differ. The [scenarios](#behaviour) decide |
| `SAFE` | Nothing to do |

## Steps

| Change | Verdict |
| --- | --- |
| Approval renamed, removed or turned into another type of step | Breaking; warning if no case is known to be paused there |
| Another step renamed or removed | Warning; breaking if a failed case is known to be there |
| Rename declared under `moves`, to a step of the same type | Safe |
| `moves` entry dropped | Breaking; safe if no case is known to be paused there |
| A step needs a field that a paused case does not have yet | Breaking |
| Approval no longer accepts an answer | Breaking |
| Write tool called at another place in its step | Warning: a retry would use another idempotency key |
| Step added, edge rerouted, step does something else | Behaviour |

## State

| Change | Verdict |
| --- | --- |
| Field renamed, narrowed or given another type | Breaking |
| Field removed | Breaking if a step after a pause may use it, otherwise warning |
| Required field removed or no longer required | Breaking: callers still send it |
| Required field without a default added, or a field made required | Breaking |
| Optional field added, or a field widened | Safe |
| Default changed | Behaviour |

## Tools

A tool server is shared by both releases, so a change must also suit the old one.

| Change | Verdict |
| --- | --- |
| Write tool loses its approval, or is relabelled as a read | Blocked |
| A write sends a field that whoever approves a paused case was not shown | Breaking: the write [is refused](security.md#writes-need-an-approval) |
| Tool needs a new input or accepts less, or loses a result | Breaking |
| Input no longer taken | Warning; breaking if the tool refuses unknown inputs |
| Write waits for another approval, tool moves to another server, result can hold new values | Warning |
| Change the rules cannot judge, such as a pattern | Warning |
| Description changed | Behaviour |
| New optional input, new result | Safe; behaviour if the agent starts to use it |

## Other agents

A changed card is judged like a changed tool: new required input or lost result breaking, new optional input safe.

## Everything else

| Change | Verdict |
| --- | --- |
| API scope changed | Breaking |
| A result that callers get is removed, or may now be missing | Breaking |
| Lower limits, looser limits for the behaviour check, field no longer redacted, feature changed or removed, package version changed | Warning |
| Prompt, model, custom code, generator or runtime changed | Behaviour |

## Behaviour

If the rules leave a `BEHAVIOUR` or `WARNING` and nothing is blocked yet, every scenario runs five times on each
release: the new one from its files, the old one in the image that `forge apply` built. Tools are played from the
scenario. Plain code scores the runs.

| Result | Verdict for every behaviour change |
| --- | --- |
| A critical scenario fails in any run of the new release, even if it failed before | Blocked |
| The pass rate falls by more than 5 points | Blocked |
| It falls by less, or one scenario gets clearly worse while others make up for it | Warning |
| Anything else | Safe |
| The old image is not on this computer, and no critical scenario fails | Stays `BEHAVIOUR` |

Both numbers can be changed in `agent.yaml`:

```yaml
behaviour: {runs: 5, max_drop: 5}
```

A scenario that expects something only the new release can do counts as failed on the old one, which makes room for a
drop elsewhere. The count after "was" shows it.

## Versions and exit codes

Breaking changes need a major version, additions a minor one, everything else a patch. The version does not
depend on how many cases happen to be paused.

| Exit code | Meaning |
| --- | --- |
| 0 | Safe |
| 1 | The command failed |
| 2 | Blocked by a breaking change, by the scenarios or by a version that is too low |
| 3 | Warnings or behaviour changes; `--accept-warnings` turns this into 0 |

## Side by side

`forge plan --side-by-side` judges an upgrade after which the old release stays until its last case is finished.
Whatever is only about saved cases becomes safe. The rest counts as before, because both releases share the callers
and the tool servers:

| Change | Side by side |
| --- | --- |
| Step renamed, removed or changed, field narrowed or missing | Safe |
| Approval no longer accepts an answer | Warning: somebody may still send it for a new case |
| Any change to a field that callers send | As above |
| Any change to a tool, the API, a limit or a package | As above |

The version needed is the same either way.

## What `forge apply` does

A router keeps the address of the agent. It sends a new case to the current release and everything else to the release
recorded on the case. The new release starts next to the old one, which goes on working.

| Step | In place | Side by side | If it fails |
| --- | --- | --- | --- |
| 1 | Check that both releases are the ones in the plan, and build the image | The same | Nothing has changed |
| 2 | Start the new release | The same | The new release is removed |
| 3 | Smoke test: right release, tools, other agents and features as locked, documents can be searched. An agent or context store that does not answer is only a note | The same | The new release is removed |
| 4 | Close the old release: new cases and answers get a 503 | Nothing closes | The old one opens again |
| 5 | Count, judge and look up the waiting cases again | Not needed | The old one opens again |
| 6 | Hand over the waiting cases and open the new release, in one transaction | Open the new release; the old one keeps its cases | Run `forge apply` again |

After step 6 the new release may have changed cases, so there is no way back. The old one shuts down by itself when it
has no cases left, and the next `forge apply` removes its container. A failed case counts until it has been retried.

If the router itself has changed, it is replaced before step 2, and the agent cannot be reached for a few seconds.
