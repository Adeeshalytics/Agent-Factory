"""What the charts make of a release, without a cluster."""

import json
import runpy
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from forge.apply import helm
from forge.apply.helm import CHARTS, Helm, read_settings, release_values, router_values
from forge.apply.images import DeployError, run
from forge.lock.release import Release, current
from tests.plan.build import AGENT

SANCTIONS = AGENT.parent / "sanctions-check"
IMAGE = "registry/agent@sha256:" + "0" * 64
API = {"clusterApi": [{"cidr": "10.0.0.1/32", "port": 6443}]}

Objects = dict[tuple[str, str], Any]


def render(chart: str, values: dict[str, Any]) -> Objects:
    text = run("helm", "template", "test", str(CHARTS / chart), "-f", "-", given=json.dumps(values))
    return {(o["kind"], o["metadata"]["name"]): o for o in yaml.safe_load_all(text) if o}


def release_of(folder: Path) -> Release:
    return current(folder / "agent.yaml")


def rendered(folder: Path) -> Objects:
    settings = read_settings(folder / "kubernetes.yaml")
    release = release_of(folder)
    values = router_values(release.spec.name, settings, IMAGE) | API
    return render("release", release_values(release, settings, IMAGE)) | render("router", values)


@pytest.fixture(scope="module")
def fraud() -> Objects:
    return rendered(AGENT)


@pytest.fixture(scope="module")
def sanctions() -> Objects:
    return rendered(SANCTIONS)


def reached(policy: Any) -> set[tuple[str, int]]:
    """Whom a policy lets its pods call, as the last label and the port."""
    return {
        (list(peer["podSelector"]["matchLabels"].values())[-1], port["port"])
        for rule in policy["spec"]["egress"]
        for peer in rule["to"]
        if "podSelector" in peer
        for port in rule["ports"]
    }


def of(objects: Objects, kind: str, part: str) -> Any:
    label = "agent-factory/part"
    return next(
        o for (k, _), o in objects.items() if k == kind and o["metadata"]["labels"][label] == part
    )


def test_a_release_reaches_only_what_its_spec_uses(fraud: Objects, sanctions: Objects) -> None:
    always = {("kube-dns", 53), ("postgres", 5432)}
    assert reached(of(fraud, "NetworkPolicy", "release")) == always | {
        ("bank-tools", 8000),
        ("keycloak", 8080),
        ("router", 8000),
        ("context-store", 8000),
    }
    assert reached(of(sanctions, "NetworkPolicy", "release")) == always | {("sanctions-list", 8000)}


def test_only_its_own_router_reaches_a_release(fraud: Objects) -> None:
    policy = of(fraud, "NetworkPolicy", "release")["spec"]

    assert policy["policyTypes"] == ["Ingress", "Egress"]
    router = {"agent-factory/agent": "fraud-triage", "agent-factory/part": "router"}
    [rule] = policy["ingress"]
    assert rule["from"] == [{"podSelector": {"matchLabels": router}}]


def test_the_router_has_no_way_to_the_tools(fraud: Objects) -> None:
    assert reached(of(fraud, "NetworkPolicy", "router")) == {
        ("kube-dns", 53),
        ("postgres", 5432),
        ("redis", 6379),
        ("keycloak", 8080),
        ("mock-bank", 8080),
        ("release", 8000),
    }


def test_only_pods_that_use_a_tool_server_carry_its_label(
    fraud: Objects, sanctions: Objects
) -> None:
    def labels(objects: Objects, part: str) -> set[str]:
        found = of(objects, "Deployment", part)["spec"]["template"]["metadata"]["labels"]
        return {name for name in found if name.startswith("agent-factory/uses-")}

    assert labels(fraud, "release") == {"agent-factory/uses-bank"}
    assert labels(sanctions, "release") == {"agent-factory/uses-sanctions-list"}
    assert labels(fraud, "router") == set()


def pods(objects: Objects) -> Iterator[Any]:
    for (kind, _), each in objects.items():
        if kind == "Deployment":
            yield each["spec"]["template"]["spec"]
        elif kind == "CronJob":
            yield each["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def test_every_pod_is_locked_down(fraud: Objects) -> None:
    found = list(pods(fraud))
    assert len(found) == 3
    for pod in found:
        assert pod["securityContext"]["runAsNonRoot"] is True
        for container in pod["containers"]:
            assert container["image"] == IMAGE
            assert container["resources"]["limits"]["memory"]
            assert container["securityContext"] == {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            }


def test_only_the_retire_job_may_talk_to_the_cluster(fraud: Objects) -> None:
    accounts = [pod.get("serviceAccountName") for pod in pods(fraud)]
    tokens = [pod.get("automountServiceAccountToken") for pod in pods(fraud)]

    assert sorted(zip(accounts, tokens, strict=True), key=str) == [
        ("fraud-triage-retire", None),
        (None, False),
        (None, False),
    ]
    assert fraud["Role", "fraud-triage-retire"]["rules"] == [
        {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["list"]},
        {"apiGroups": ["apps"], "resources": ["deployments/scale"], "verbs": ["patch"]},
    ]


def test_secrets_are_named_and_never_written_out(fraud: Objects) -> None:
    container = of(fraud, "Deployment", "release")["spec"]["template"]["spec"]["containers"][0]
    secret = {
        each["name"]: each["valueFrom"]["secretKeyRef"]["key"]
        for each in container["env"]
        if "valueFrom" in each
    }
    assert secret == {
        "DATABASE_URL": "database-url",
        "ADMIN_TOKEN": "admin-token",
        "OAUTH_CLIENT_SECRET": "oauth-client-secret",
    }


def test_a_release_starts_with_all_the_workers_it_must_have(fraud: Objects) -> None:
    assert of(fraud, "Deployment", "release")["spec"]["replicas"] == 2
    scaler = of(fraud, "HorizontalPodAutoscaler", "release")["spec"]
    assert (scaler["minReplicas"], scaler["maxReplicas"]) == (2, 4)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    shutil.copy(AGENT / "kubernetes.yaml", tmp_path)
    return tmp_path


def edit(folder: Path, old: str, new: str) -> None:
    path = folder / "kubernetes.yaml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ("  bank: {", "  bnak: {", "does not say where tools.bank is"),
        ("  sanctions-check:\n", "  other:\n", "does not say where agents.sanctions-check is"),
        ("context_store: {", "traces: {", "does not say where context_store is"),
    ],
)
def test_an_address_that_is_missing_stops_the_deployment(
    folder: Path, old: str, new: str, said: str
) -> None:
    edit(folder, old, new)
    with pytest.raises(DeployError, match=said):
        release_values(release_of(AGENT), read_settings(folder / "kubernetes.yaml"), IMAGE)


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ("context: agent-factory\n", "", "context: Field required"),
        (", pods: {app: bank-tools}", "", "either pods .* or network"),
        ("pods: {app: redis}", "pods: {}", "redis.pods"),
        ("secret: fraud-triage", "password: x", "password: Extra inputs"),
    ],
)
def test_settings_that_are_wrong_are_refused(folder: Path, old: str, new: str, said: str) -> None:
    edit(folder, old, new)
    with pytest.raises(DeployError, match=said):
        read_settings(folder / "kubernetes.yaml")


def test_a_place_outside_the_cluster_is_a_network(folder: Path) -> None:
    edit(folder, "pods: {app: bank-tools}", "network: 10.1.0.0/16")
    edit(folder, "http://bank-tools:8000/mcp", "https://tools.bank.example/mcp")

    values = release_values(release_of(AGENT), read_settings(folder / "kubernetes.yaml"), IMAGE)

    way = {
        "to": [{"ipBlock": {"cidr": "10.1.0.0/16"}}],
        "ports": [{"port": 443, "protocol": "TCP"}],
    }
    assert way in values["egress"]


def test_every_command_names_the_cluster(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever used another cluster last must not find an agent there."""
    said: list[tuple[str, ...]] = []

    def record(*arguments: str, **_: Any) -> str:
        said.append(arguments)
        return '{"items": []}'

    monkeypatch.setattr(helm, "run", record)
    host = Helm(folder, "fraud-triage")
    assert not host.is_deployed()
    assert host.started() == []
    host.stop("1.0.0")

    assert [arguments[0] for arguments in said] == ["kubectl", "kubectl", "helm"]
    for program, *arguments in said:
        name = "--context" if program == "kubectl" else "--kube-context"
        assert f"{name}=agent-factory" in arguments
        assert "--namespace=agents" in arguments


@pytest.mark.parametrize(
    ("before", "undone"),
    [
        (["superseded", "deployed", "failed"], ("rollback", "fraud-triage-router", "2")),
        (["failed"], ("uninstall", "fraud-triage-router")),
        (None, None),
    ],
)
def test_a_router_that_does_not_start_is_taken_back(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: list[str] | None,
    undone: tuple[str, ...] | None,
) -> None:
    said: list[tuple[str, ...]] = []

    def play(program: str, *arguments: str, **_: Any) -> str:
        said.append(arguments)
        if arguments[0] == "upgrade":
            raise DeployError("not ready")
        if arguments[0] == "history":
            if before is None:
                raise DeployError("the cluster is gone")
            return json.dumps([{"revision": n + 1, "status": s} for n, s in enumerate(before)])
        return '{"items": []}'

    monkeypatch.setattr(helm, "run", play)
    monkeypatch.setattr(helm, "build_router", lambda: "agent-factory/router:1")
    monkeypatch.setattr(helm, "docker", lambda *_: f"digest: sha256:{'0' * 64}")

    with pytest.raises(DeployError, match="not ready") as failed:
        Helm(folder, "fraud-triage").start_router()

    if undone:
        assert said[-1][: len(undone)] == undone
    else:
        assert "going back failed too: the cluster is gone" in str(failed.value)


def test_only_releases_that_are_over_are_scaled_down() -> None:
    script = runpy.run_path(str(CHARTS / "router" / "files" / "retire.py"))
    running = {"1.0.0": 2, "1.1.0": 0, "2.0.0": 2}
    patched: dict[str, Any] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patched[request.url.path] = json.loads(request.content)
            return httpx.Response(200)
        assert "agent-factory/agent=fraud" in request.url.params["labelSelector"]
        label = "app.kubernetes.io/version"
        items = [
            {
                "metadata": {"name": f"fraud-{v.replace('.', '-')}", "labels": {label: v}},
                "spec": {"replicas": count},
            }
            for v, count in running.items()
        ]
        return httpx.Response(200, json={"items": items})

    cluster = httpx.Client(base_url="http://cluster", transport=httpx.MockTransport(answer))

    assert script["scale_down"](cluster, "fraud", {"0.9.0", "1.0.0", "1.1.0"}) == ["1.0.0"]
    assert patched == {"/deployments/fraud-1-0-0/scale": {"spec": {"replicas": 0}}}
