"""Both agents in a real Kubernetes cluster, which deploy/cluster/up.sh starts."""

import json
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import Result

from forge.apply import helm
from forge.apply.images import DeployError, docker, run
from tests.apply.live import Caller, Demo
from tests.plan.build import AGENT

CLUSTER = Path(__file__).parents[2] / "cluster.yaml"
SIGN_IN = "http://127.0.0.1:28190/realms/agents/protocol/openid-connect/token"
SANCTIONS = re.findall(
    r"(?m)^version: (.*)", (AGENT.parent / "sanctions-check" / "agent.yaml").read_text("utf-8")
)[0]
REGISTRY = "127.0.0.1:28500/"
HERE = ("--context=agent-factory", "--namespace=agents")

# Prints the addresses that can be reached. A name that nobody knows is an error, not a closed door.
KNOCK = """
import socket, sys
for address in sys.argv[1:]:
    host, port = address.rsplit(":", 1)
    found = socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM)[0][4]
    try:
        socket.create_connection(found, 3).close()
        print(address)
    except OSError:
        pass
"""

Knock = Callable[..., set[str]]


@pytest.fixture(scope="session", autouse=True)
def cluster() -> Iterator[None]:
    os.environ["KUBECONFIG"] = str(CLUSTER)
    os.environ["FORGE_TOKEN_URL"] = SIGN_IN
    yield
    del os.environ["KUBECONFIG"], os.environ["FORGE_TOKEN_URL"]


def kubectl(*arguments: str, given: str | None = None) -> str:
    return run("kubectl", *HERE, *arguments, given=given)


class InCluster(Demo):
    def __init__(self, folder: Path, plans: Path, name: str, port: int) -> None:
        super().__init__(folder, plans, name, port)
        self.environment = {}
        self.bank = Caller(self.url, "bank", SIGN_IN)
        self.analyst = Caller(self.url, "analyst", SIGN_IN)
        self.database = name.replace("-", "_")

    def plan(self, *options: str) -> Result:
        return super().plan("--kubernetes", *options)

    def pods(self, part: str, version: str = "") -> list[str]:
        """The names of the pods that are not about to stop."""
        selector = f"agent-factory/agent={self.name},agent-factory/part={part}"
        if version:
            selector += f",app.kubernetes.io/version={version}"
        found = json.loads(kubectl("get", "pods", f"--selector={selector}", "--output=json"))
        names = [each["metadata"] for each in found["items"]]
        return [each["name"] for each in names if "deletionTimestamp" not in each]

    def replicas(self, version: str) -> int:
        name = f"{self.name}-{version.replace('.', '-')}"
        found = json.loads(kubectl("get", "deployment", name, "--output=json"))
        return int(found["spec"]["replicas"])

    def bank_cases(self) -> int:
        """Only the bank's tools can reach the bank, so they are asked."""
        ask = "import urllib.request as r; print(r.urlopen('http://mock-bank:8080/cases').read())"
        said = kubectl("exec", "deployment/bank-tools", "--", ".venv/bin/python", "-c", ask)
        return said.count(f'"alertId":"{self.alert}"')


def installed(demo: InCluster) -> list[str]:
    said = run("helm", "list", "--short", "--kube-context=agent-factory", "--namespace=agents")
    return [name for name in said.split() if name.startswith(demo.name)]


def in_database(command: str) -> None:
    kubectl("exec", "deployment/postgres", "--", "psql", "-U", "postgres", "-c", command)


def uninstall(demo: InCluster) -> None:
    for release in installed(demo):
        run("helm", "uninstall", release, "--wait", "--kube-context=agent-factory", HERE[1])


@pytest.fixture(scope="session")
def sanctions(tmp_path_factory: pytest.TempPathFactory) -> Iterator[InCluster]:
    """The sanctions agent as it is committed, because the fraud agent checks who answers it."""
    folder = AGENT.parent / "sanctions-check"
    demo = InCluster(folder, tmp_path_factory.mktemp("sanctions"), folder.name, 28201)
    was_there = installed(demo)
    planned = demo.plan()
    assert planned.exit_code == 0, planned.output
    done = demo.apply()
    assert done.exit_code == 0, done.output
    yield demo
    if not was_there:
        uninstall(demo)


@pytest.fixture
def demo(tmp_path: Path, sanctions: InCluster) -> Iterator[InCluster]:
    """A copy of the fraud agent with its own name, secret, database and port."""
    folder = tmp_path / "agent"
    shutil.copytree(AGENT, folder)
    name = f"fraud-{uuid4().hex[:6]}"
    rename(folder, "fraud-triage", name)
    demo = InCluster(folder, tmp_path, name, 28202)
    demo.edit("secret: fraud-triage", f"secret: {name}", helm.SETTINGS)
    demo.edit("node_port: 30100", "node_port: 30102", helm.SETTINGS)
    in_database(f"CREATE DATABASE {demo.database}")
    secret = {
        "database-url": f"postgresql://postgres:postgres@postgres:5432/{demo.database}",
        "redis-url": "redis://redis:6379",
        "admin-token": uuid4().hex,
        "oauth-client-secret": "local-fraud-triage",
    }
    body = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name}, "stringData": secret}
    kubectl("apply", "--filename=-", given=json.dumps(body))
    try:
        put(demo)
        yield demo
    finally:
        uninstall(demo)
        kubectl("delete", "secret", name)
        in_database(f"DROP DATABASE {demo.database} WITH (FORCE)")
        for image in set(docker("images", "--quiet", f"*/agent-factory/{name}").split()):
            docker("rmi", "--force", image)


def rename(folder: Path, old: str, new: str) -> None:
    """Under another name an agent is another agent, which starts at 1.0.0."""
    package, other = old.replace("-", "_"), new.replace("-", "_")
    (folder / other).mkdir()
    shutil.move(folder / package / "extensions", folder / other / "extensions")
    for gone in (package, "releases", "sdk"):
        shutil.rmtree(folder / gone)
    spec = folder / "agent.yaml"
    text = re.sub(r"(?m)^version: .*", "version: 1.0.0", spec.read_text(encoding="utf-8"))
    text = text.replace(f"name: {old}\n", f"name: {new}\n").replace("600/", "6000/")
    spec.write_text(text, encoding="utf-8")


def put(demo: InCluster) -> None:
    demo.release()
    planned = demo.plan()
    assert "is the first release" in planned.stdout, planned.output
    first = demo.apply()
    assert first.exit_code == 0, first.output


def until(true: Callable[[], bool], seconds: float) -> None:
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.5)


def knock(pod: str, *addresses: str, where: tuple[str, ...] = HERE) -> set[str]:
    command = (".venv/bin/python", "-c", KNOCK, *addresses)
    said = run("kubectl", *where, "exec", pod, "--", *command)
    return set(said.split())


@pytest.fixture
def stranger(demo: InCluster) -> Iterator[Knock]:
    """A pod in another namespace, which no rule holds back."""
    name = f"stranger-{uuid4().hex[:6]}"
    here = (HERE[0], "--namespace=default")
    [router, *_] = demo.pods("router")
    path = "--output=jsonpath={.spec.containers[0].image}"
    image = kubectl("get", "pod", router, path)
    run("kubectl", *here, "run", name, f"--image={image}", "--command", "--", "sleep", "600")
    try:
        run("kubectl", *here, "wait", f"pod/{name}", "--for=condition=Ready", "--timeout=60s")
        yield lambda *addresses: knock(name, *addresses, where=here)
    finally:
        run("kubectl", *here, "delete", "pod", name, "--now")


def test_nothing_is_reached_that_the_spec_does_not_use(
    demo: InCluster, sanctions: InCluster, stranger: Knock
) -> None:
    release, sanctions_release = (
        f"{demo.name}-1-0-0:8000",
        f"{sanctions.name}-{SANCTIONS.replace('.', '-')}:8000",
    )
    bank, tools, lists = "mock-bank:8080", "bank-tools:8000", "sanctions-list:8000"
    postgres, redis, keycloak = "postgres:5432", "redis:6379", "keycloak:8080"
    mine, theirs = f"{demo.name}:8000", f"{sanctions.name}:8000"
    cluster = "kubernetes.default.svc:443"
    # The registry stands for the internet, so that this also works without one.
    networks = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
    outside = docker("inspect", f"--format={networks}", "agentfactory-cluster-registry-1") + ":5000"

    everything = {
        release, sanctions_release, bank, tools, lists, postgres, redis, keycloak, theirs,
        cluster, outside,
    }  # fmt: skip

    # Left out is its own service, which every pod reaches if it is the one that is picked.
    [pod, *_] = demo.pods("release")
    assert knock(pod, *everything - {release}) == {postgres, keycloak, tools, theirs}
    [pod, *_] = sanctions.pods("release")
    assert knock(pod, *everything - {sanctions_release}) == {postgres, lists}
    [pod, *_] = demo.pods("router")
    assert knock(pod, *everything) == {postgres, redis, keycloak, release, bank}
    [pod, *_] = sanctions.pods("router")
    assert sanctions_release in knock(pod, *everything)

    # Nor does somebody in the same cluster get in, except where a sign-in is checked.
    def far(address: str) -> str:
        host, port = address.split(":")
        return f"{host}.agents.svc:{port}"

    inside = {release, sanctions_release, bank, tools, lists, postgres, redis}
    doors = {mine, theirs, keycloak}
    found = stranger(*map(far, inside | doors), cluster, outside)
    assert found == {*map(far, doors), cluster, outside}


def test_waiting_cases_survive_an_upgrade_and_a_lost_pod(demo: InCluster) -> None:
    demo.alert = "alert-3"
    with ThreadPoolExecutor(6) as many:
        waiting = list(many.map(demo.start, range(6)))
    opened_before = demo.bank_cases()

    demo.edit("analyst_check", "human_review")
    demo.edit("version: 1.0.0", "version: 2.0.0")
    bad = demo.plan()
    assert bad.exit_code == 2
    assert "6 of 6 paused cases wait there and cannot resume" in bad.stdout

    # Declared, but built for a tool that the server does not offer
    demo.edit("\nguardrails", "\nmoves: [{from: analyst_check, to: human_review}]\n\nguardrails")
    demo.edit("The customer an alert is about.", "Another tool.", "tools/bank.json")
    demo.release()
    # Somebody else may have built the old release, whose scenarios run in its image.
    docker("rmi", *(f"{where}agent-factory/{demo.name}:1.0.0" for where in ("", REGISTRY)))
    tested = demo.plan()
    assert "SAFE       300 of 300 scenario runs pass (was 300)" in tested.stdout, tested.output
    failed = demo.apply()
    assert failed.exit_code == 1, failed.output
    assert 'tool "get_customer" is not the one this release was built for' in failed.stderr
    assert installed(demo) == [f"{demo.name}-1-0-0", f"{demo.name}-router"]
    assert demo.answer(waiting[0], "escalate")["status"] == "finished"

    demo.edit("Another tool.", "The customer an alert is about.", "tools/bank.json")
    demo.edit("version: 2.0.0", "version: 2.0.1")
    demo.release()
    good = demo.plan()
    assert good.exit_code == 0, good.output
    done = demo.apply()
    assert done.exit_code == 0, done.output
    assert installed(demo) == [f"{demo.name}-2-0-1", f"{demo.name}-router"]

    assert len(demo.pods("release", "2.0.1")) == 2
    with ThreadPoolExecutor(5) as many:
        going_on = many.map(demo.answer, waiting[1:], ["escalate"] * 5)
        kubectl("delete", "pod", demo.pods("release", "2.0.1")[0], "--now", "--wait=false")
        finished = list(going_on)
    assert {(case["status"], case["release"]) for case in finished} == {("finished", "2.0.1")}
    assert demo.bank_cases() == opened_before + 6


def test_an_old_release_is_scaled_down_after_its_last_case(demo: InCluster) -> None:
    waiting = [demo.start() for _ in range(2)]
    demo.edit("[low, medium, high]", "[low, high]")
    extension = next(demo.spec.parent.glob("*/extensions/fake_model.py"))
    demo.edit('"medium"', '"high"', str(extension.relative_to(demo.spec.parent)))
    demo.edit("version: 1.0.0", "version: 2.0.0")
    demo.release()
    assert demo.plan("--side-by-side", "--no-scenarios").exit_code == 3
    beside = demo.apply("--accept-warnings")
    assert beside.exit_code == 0, beside.output

    def retire() -> None:
        name = f"{demo.name}-retire"
        job = f"{demo.name}-{uuid4().hex[:6]}"
        kubectl("create", "job", job, f"--from=cronjob/{name}")
        kubectl("wait", f"job/{job}", "--for=condition=Complete", "--timeout=60s")
        kubectl("delete", "job", job)

    retire()
    assert (demo.replicas("1.0.0"), demo.replicas("2.0.0")) == (2, 2)
    ended = [demo.answer(case, "escalate") for case in waiting]
    assert {(case["status"], case["release"]) for case in ended} == {("finished", "1.0.0")}

    # The release notices by itself, and its last pods may have been started again by then.
    time.sleep(5)
    retire()
    assert (demo.replicas("1.0.0"), demo.replicas("2.0.0")) == (0, 2)
    until(lambda: demo.pods("release", "1.0.0") == [], 60)
    # The autoscaler, which wants two at least, looks every 15 seconds.
    time.sleep(20)
    assert demo.replicas("1.0.0") == 0
    assert demo.analyst.get(f"/v1/cases/{waiting[0]}").json()["status"] == "finished"


def test_a_failed_start_says_why_and_changes_nothing(
    demo: InCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = demo.start()
    before = demo.pods("router"), demo.pods("release")
    monkeypatch.setattr(helm, "WAIT", "15s")
    settings = demo.spec.parent / helm.SETTINGS
    good = settings.read_text(encoding="utf-8")
    demo.edit(f"secret: {demo.name}", "secret: missing", helm.SETTINGS)
    host = helm.Helm(demo.spec.parent, demo.name)

    with pytest.raises(DeployError, match='secret "missing" not found'):
        host.start_router()
    until(lambda: demo.pods("router") == before[0], 30)

    demo.edit("version: 1.0.0", "version: 1.0.1")
    demo.release()
    settings.write_text(good, encoding="utf-8")
    assert demo.plan("--no-scenarios").exit_code == 0
    # Only the release does not start.
    real = helm.release_values
    monkeypatch.setattr(helm, "release_values", lambda *a: real(*a) | {"secret": "missing"})
    failed = demo.apply()
    assert failed.exit_code == 1, failed.output
    assert 'secret "missing" not found' in failed.stderr
    assert installed(demo) == [f"{demo.name}-1-0-0", f"{demo.name}-router"]
    assert demo.pods("release") == before[1]
    assert demo.answer(case, "clear")["status"] == "finished"


def test_the_autoscaler_can_measure_the_workers(demo: InCluster) -> None:
    def measures() -> bool:
        found = json.loads(kubectl("get", "hpa", f"{demo.name}-1-0-0", "--output=json"))
        conditions = {c["type"]: c["status"] for c in found["status"].get("conditions", [])}
        return conditions.get("ScalingActive") == "True"

    until(measures, 120)
