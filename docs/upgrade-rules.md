# Upgrade rules

`forge plan` compares two releases with fixed rules. No model takes part in the decision. Until it can ask a
running agent for its paused cases, it assumes that every approval has some.

| Verdict | Meaning |
| --- | --- |
| `BLOCKED` | Not allowed in any version |
| `BREAKING` | A paused case, a caller or the old release would fail |
| `WARNING` | Probably harmless, but a person should look |
| `BEHAVIOUR` | No case is lost, but answers may differ. Not tested yet |
| `SAFE` | Nothing to do |

## Steps

| Change | Verdict |
| --- | --- |
| Approval renamed, removed or turned into another type of step | Breaking; warning if no case is known to be paused there |
| Another step renamed or removed | Warning; breaking if a failed case is known to be there |
| Rename declared under `moves`, to a step of the same type | Safe |
| `moves` entry dropped | Breaking; safe if no case is known to be paused there |
| A step needs a field that a paused case does not have yet | Breaking |
| Write tool called at another place in its step | Warning: a retry would use another idempotency key |
| Step added, edge rerouted, step does something else | Behaviour |

## State

| Change | Verdict |
| --- | --- |
| Field renamed, narrowed or given another type | Breaking |
| Field removed | Breaking if a step after a pause may use it, otherwise warning |
| Required field without a default added, or a field made required | Breaking |
| Optional field added, or a field widened | Safe |
| Default changed | Behaviour |

## Tools

A tool server is shared by both releases, so a change must also suit the old one.

| Change | Verdict |
| --- | --- |
| Write tool loses its approval, or is relabelled as a read | Blocked |
| Tool needs a new input or accepts less, or loses a result | Breaking |
| Input no longer taken | Warning; breaking if the tool refuses unknown inputs |
| Write waits for another approval, tool moves to another server, result can hold new values | Warning |
| Change the rules cannot judge, such as a pattern | Warning |
| Description changed | Behaviour |
| New optional input, new result | Safe; behaviour if the agent starts to use it |

## Everything else

| Change | Verdict |
| --- | --- |
| API scope changed | Breaking |
| Lower limits, field no longer redacted, feature changed or removed, package version changed | Warning |
| Prompt, model, custom code, generator or runtime changed | Behaviour |

## Versions and exit codes

Breaking changes need a major version, additions a minor one, everything else a patch. The version does not
depend on how many cases happen to be paused.

| Exit code | Meaning |
| --- | --- |
| 0 | Safe |
| 1 | The command failed |
| 2 | Blocked by a breaking change or a version that is too low |
| 3 | Warnings or behaviour changes; `--accept-warnings` turns this into 0 |
