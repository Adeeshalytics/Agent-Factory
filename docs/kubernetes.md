# Kubernetes

`forge plan --kubernetes` and `forge apply` do the [same steps](upgrade-rules.md#what-forge-apply-does) in a cluster as
in Docker, with Helm. They need `helm` 4, `kubectl` and a registry that the cluster can read.

## Try it

This starts a cluster in Docker (k3s, about 3 GB of memory with the agents) and the services of the demo in it. Your own
clusters and `~/.kube/config` stay as they are:

```sh
sh deploy/cluster/up.sh
export KUBECONFIG=cluster.yaml
export FORGE_TOKEN_URL=http://127.0.0.1:28190/realms/agents/protocol/openid-connect/token
uv run forge plan agents/sanctions-check/agent.yaml --kubernetes --url http://127.0.0.1:28201 --out plan.json
uv run forge apply plan.json
uv run forge plan agents/fraud-triage/agent.yaml --kubernetes --url http://127.0.0.1:28200 --out plan.json
uv run forge apply plan.json
```

Remove it with `docker compose -f deploy/cluster/compose.yaml down`, which deletes its cases too.

## Your own cluster

[kubernetes.yaml](../agents/fraud-triage/kubernetes.yaml), next to `agent.yaml`, says where the agent runs. Forge always
uses the cluster named there, never the one that happens to be selected. For each address the file says who answers it,
because network rules know no names:

```yaml
tools:
  bank: {url: "https://tools.bank.example/mcp", network: 10.1.0.0/16}  # outside the cluster
  other: {url: "http://other:8000/mcp", pods: {app: other}, namespace: tools}  # inside
```

If `agent.yaml` uses something that has no address here, nothing is deployed. The file holds no secrets, only the name
of a Secret with these keys:

| Key | For |
| --- | --- |
| `database-url`, `admin-token` | Always |
| `redis-url` | The router |
| `oauth-client-secret` | An agent that asks others or the context store |
| `model-api-key`, `otlp-headers` | If the model or the trace collector wants them |

`deploy/helm/demo` is only for trying it out: it has known passwords and one copy of everything.

## What runs

- Each release is a Helm release of its own, so two can run side by side. Images are started by digest.
- A release has two to four workers, by CPU load. The router has two copies. Pods are replaced one at a time.
- Pods run without root, with a read-only file system, no extra rights and no access to the cluster.
- A release that was replaced ends after its last case. Kubernetes would start it again, so a small job looks every five
  minutes and scales it to 0. It is the only pod that may talk to the cluster, and can only list and scale deployments.
  The next `forge apply` removes the release.
- If a new router does not start, the previous one is put back.

## Network rules

Everything that is not listed is refused, in both directions:

| Pod | May be reached by | May reach |
| --- | --- | --- |
| Release | Its own router | Database; sign-in, tool servers, agents, context store and model only if `agent.yaml` uses them |
| Router | Everybody, because it checks the sign-in | Its releases, database, Redis, sign-in, callback addresses |
| Scaling job | Nobody | Database, the cluster's API |

All of them may ask the cluster's DNS, and send traces if that is set.

Tool servers need a rule of their own. A release carries the label `agent-factory/uses-<server>: "true"` for each tool
server in its `agent.yaml`, and [the demo](../deploy/helm/demo/templates/network.yaml) lets only those in at the bank's
tools. A test tries every way from every kind of pod, and from a pod in another namespace.

What the rules do not cover:

- The cluster needs a network plugin that enforces them. Some accept the rules and ignore them.
- Whoever may create pods in the namespace can give them any label.
- DNS stays open, and a name that is looked up can carry data out.
- A rule names a network, not a host name. A model on the internet needs a wide one, or a proxy in between.
