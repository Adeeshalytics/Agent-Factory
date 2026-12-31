"""Runs releases in Kubernetes: every release and the router are Helm releases of their own.

What a pod may reach follows from the release. An agent gets a way to a tool server only if its
agent.yaml uses that server.
"""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from forge.apply.images import (
    ROOT,
    DeployError,
    build_release,
    build_router,
    docker,
    image,
    is_built,
    run,
)
from forge.generate.contracts import Schema
from forge.lock.release import Release
from forge.spec.models import AgentStep

SETTINGS = "kubernetes.yaml"
CHARTS = ROOT / "deploy" / "helm"
# How long a pod may take to be ready.
WAIT = "180s"
PORTS = {"http": 80, "https": 443}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Peer(Strict):
    """Who stands behind an address. Network rules know pods and networks, but no names."""

    pods: dict[str, str] | None = Field(default=None, min_length=1)
    namespace: str | None = None
    network: str | None = None

    @model_validator(mode="after")
    def _one_of_both(self) -> "Peer":
        if (self.pods is None) == (self.network is None):
            raise ValueError("say who answers there: either pods (their labels) or network")
        if self.namespace and self.network:
            raise ValueError("a network has no namespace")
        return self

    def rule(self, *ports: int) -> Schema:
        peer: Schema = {"ipBlock": {"cidr": self.network}}
        if self.pods:
            peer = {"podSelector": {"matchLabels": self.pods}}
        if self.namespace:
            name = {"kubernetes.io/metadata.name": self.namespace}
            peer["namespaceSelector"] = {"matchLabels": name}
        return {
            "to": [peer],
            "ports": [{"port": port, "protocol": "TCP"} for port in sorted(set(ports))],
        }


class Place(Peer):
    url: str

    def way(self) -> Schema:
        return self.rule(port_of(self.url))


class Store(Peer):
    """Its address holds a password, so that is in the secret."""

    port: int


class SignIn(Peer):
    issuer: str
    token_url: str
    keys_url: str
    client: str
    audience: str

    def way(self) -> Schema:
        return self.rule(port_of(self.token_url), port_of(self.keys_url))


class Scaling(Strict):
    min: int = Field(default=2, ge=1)
    max: int = Field(default=4, ge=1)
    cpu: int = Field(default=70, ge=1, le=100)


class Service(Strict):
    type: Literal["ClusterIP", "NodePort", "LoadBalancer"] = "ClusterIP"
    node_port: int | None = None


class Settings(Strict):
    """kubernetes.yaml of an agent. It holds no secret, only the name of one."""

    # Always said, so that nothing ever goes to whatever cluster was used last.
    context: str
    namespace: str
    registry: str
    secret: str
    database: Store
    redis: Store
    sign_in: SignIn
    tools: dict[str, Place] = {}
    agents: dict[str, Place] = {}
    context_store: Place | None = None
    model: Place | None = None
    traces: Place | None = None
    # Where the router may send callbacks.
    callbacks: list[Place] = []
    public_url: str = ""
    service: Service = Service()
    scaling: Scaling = Scaling()


class Helm:
    """Does what Compose does, in a cluster."""

    def __init__(self, folder: Path, agent: str) -> None:
        self._folder = folder
        self._agent = agent
        self._settings = read_settings(folder / SETTINGS)
        self._pushed: dict[str, str] = {}

    def build(self, release: Release) -> None:
        # Before anything is built, because this may find that an address is missing.
        release_values(release, self._settings, "")
        self._pushed[release.spec.version] = self._push(build_release(self._folder, release))

    def find_image(self, release: Release) -> str | None:
        name = image(release)
        if is_built(name, release.hash):
            return name
        # Perhaps somebody else has built it.
        far = f"{self._settings.registry}/{name}"
        try:
            docker("pull", "--quiet", far)
        except DeployError:
            return None
        return far if is_built(far, release.hash) else None

    def is_deployed(self) -> bool:
        return bool(self._deployments("router"))

    def start_router(self) -> None:
        values = router_values(self._agent, self._settings, self._push(build_router()))
        name = f"{self._agent}-router"
        try:
            self._install("router", name, values, "router")
        except DeployError as error:
            try:
                self._undo(name)
            except DeployError as second:
                raise DeployError(f"{error}\ngoing back failed too: {second}") from error
            raise

    def start(self, release: Release) -> None:
        version = release.spec.version
        values = release_values(release, self._settings, self._pushed[version])
        self._install("release", self._name(version), values, "release", version)

    def stop(self, version: str) -> None:
        self._helm("uninstall", self._name(version), "--ignore-not-found", "--wait")

    def started(self) -> list[str]:
        return sorted(each["app.kubernetes.io/version"] for each in self._deployments("release"))

    def _name(self, version: str) -> str:
        return f"{self._agent}-{version.replace('.', '-')}"

    def _push(self, name: str) -> str:
        """The name of the pushed image by its digest, which nobody can move to another one."""
        far = f"{self._settings.registry}/{name}"
        docker("tag", name, far)
        said = docker("push", far)
        found = re.search(r"digest: (sha256:[0-9a-f]{64})", said)
        if not found:
            raise DeployError(f"docker push did not say the digest of {far}")
        return f"{far.rpartition(':')[0]}@{found[1]}"

    def _install(
        self, chart: str, name: str, values: Schema, part: str, version: str | None = None
    ) -> None:
        try:
            self._helm(
                "upgrade", "--install", name, str(CHARTS / chart), "--values=-", "--wait",
                f"--timeout={WAIT}", given=json.dumps(values),
            )  # fmt: skip
        except DeployError as error:
            why = self._why(self._selector(part, version))
            raise DeployError("\n".join([str(error), *why])) from error

    def _undo(self, name: str) -> None:
        """Without this, the next change of any kind would find a router that is half replaced."""
        done = json.loads(self._helm("history", name, "--output=json"))
        good = [each["revision"] for each in done if each["status"] in ("deployed", "superseded")]
        if good:
            self._helm("rollback", name, str(max(good)))
        else:
            self._helm("uninstall", name)

    def _why(self, selector: str) -> Iterator[str]:
        """Helm only says that it has waited long enough."""
        try:
            for pod in self._get("pods", selector):
                for each in pod["status"].get("containerStatuses", []):
                    if waiting := each["state"].get("waiting"):
                        yield f"{waiting['reason']}: {waiting.get('message', '')}"
            yield self._kubectl("logs", f"--selector={selector}", "--tail=5")
        except DeployError as error:
            yield str(error)

    def _selector(self, part: str, version: str | None = None) -> str:
        found = f"agent-factory/agent={self._agent},agent-factory/part={part}"
        return f"{found},app.kubernetes.io/version={version}" if version else found

    def _deployments(self, part: str) -> list[dict[str, str]]:
        found = self._get("deployments", self._selector(part))
        return [each["metadata"]["labels"] for each in found]

    def _get(self, kind: str, selector: str) -> list[Any]:
        said = self._kubectl("get", kind, f"--selector={selector}", "--output=json")
        found: list[Any] = json.loads(said)["items"]
        return found

    def _kubectl(self, *arguments: str) -> str:
        where = (f"--context={self._settings.context}", f"--namespace={self._settings.namespace}")
        return run("kubectl", *where, *arguments)

    def _helm(self, *arguments: str, given: str | None = None) -> str:
        where = (
            f"--kube-context={self._settings.context}",
            f"--namespace={self._settings.namespace}",
        )
        return run("helm", *arguments, *where, given=given)


def port_of(url: str) -> int:
    parts = urlsplit(url)
    return parts.port or PORTS[parts.scheme]


def read_settings(path: Path) -> Settings:
    try:
        return Settings.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except OSError as error:
        raise DeployError(f"{path}: cannot read the file: {error.strerror}") from error
    except yaml.YAMLError as error:
        raise DeployError(f"{path} is not YAML: {error}") from error
    except ValidationError as error:
        said = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()]
        raise DeployError("\n  ".join([f"{path}:", *said])) from error


def release_values(release: Release, settings: Settings, image: str) -> Schema:
    """What the chart needs to know about a release, with a way to everything it uses."""
    spec = release.spec
    servers = sorted({tool.server for tool in spec.tools.values()})
    cards = sorted({step.card for step in spec.steps.values() if isinstance(step, AgentStep)})
    tools = {name: _place(settings.tools, name, "tools") for name in servers}
    agents = {name: _place(settings.agents, name, "agents") for name in cards}
    places = [*tools.values(), *agents.values()]
    environment = {"TOOL_SERVERS": json.dumps({name: each.url for name, each in tools.items()})}
    if spec.context.features or spec.context.documents:
        store = _needed(settings.context_store, "context_store")
        environment["CONTEXT_STORE_URL"] = store.url
        places.append(store)
    if spec.model.provider != "fake":
        model = _needed(settings.model, "model")
        environment["MODEL_URL"] = model.url
        places.append(model)
    signs_in = bool(agents) or "CONTEXT_STORE_URL" in environment
    ways = [settings.database.rule(settings.database.port)]
    if signs_in:
        environment |= {
            "AGENT_SERVERS": json.dumps({name: each.url for name, each in agents.items()}),
            "OAUTH_TOKEN_URL": settings.sign_in.token_url,
            "OAUTH_CLIENT": settings.sign_in.client,
        }
        ways.append(settings.sign_in.way())
    _trace(settings, environment, places)
    return {
        "agent": spec.name,
        "version": spec.version,
        "release": release.hash,
        "image": image,
        "secret": settings.secret,
        "signsIn": signs_in,
        "uses": servers,
        "environment": environment,
        "egress": [*ways, *(each.way() for each in places)],
        "scaling": settings.scaling.model_dump(),
    }


def router_values(agent: str, settings: Settings, image: str) -> Schema:
    environment = {
        "AGENT": agent,
        "RELEASE_URL": f"http://{agent}-{{release}}:8000",
        "OAUTH_ISSUER": settings.sign_in.issuer,
        "OAUTH_KEYS_URL": settings.sign_in.keys_url,
        "OAUTH_AUDIENCE": settings.sign_in.audience,
        "PUBLIC_URL": settings.public_url,
    }
    places = list(settings.callbacks)
    _trace(settings, environment, places)
    database = settings.database.rule(settings.database.port)
    ways = [database, settings.redis.rule(settings.redis.port), settings.sign_in.way()]
    return {
        "agent": agent,
        "image": image,
        "secret": settings.secret,
        "environment": environment,
        "egress": [*ways, *(each.way() for each in places)],
        "database": database,
        "service": {"type": settings.service.type, "nodePort": settings.service.node_port},
    }


def _trace(settings: Settings, environment: dict[str, str], places: list[Place]) -> None:
    if settings.traces:
        environment["OTEL_EXPORTER_OTLP_ENDPOINT"] = settings.traces.url
        places.append(settings.traces)


def _place(places: dict[str, Place], name: str, kind: str) -> Place:
    return _needed(places.get(name), f"{kind}.{name}")


def _needed(place: Place | None, name: str) -> Place:
    if place is None:
        raise DeployError(f"{SETTINGS} does not say where {name} is, and the agent uses it")
    return place
