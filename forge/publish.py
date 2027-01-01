"""Publishes a release that somebody else can check: images for x86 and ARM, charts and signatures.

An image gets its name last. So whoever finds one by its name finds it scanned and signed.
"""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from forge.apply.helm import CHARTS
from forge.apply.images import (
    LABEL,
    ROOT,
    DeployError,
    build_options,
    docker,
    release_context,
    router_context,
    run,
)
from forge.apply.upgrade import locked
from forge.generate.build import design, outdated, package_name
from forge.lock.release import LockError, Release, lock_path

FORMAT = "forge-release/v1"
PLATFORMS = ("linux/amd64", "linux/arm64")
CHART_NAMES = ("release", "router")
CONTENT = "agent-factory/content"
BUILDER = "agent-factory-publish"
ISSUER = "https://token.actions.githubusercontent.com"

# They see the signing identity, so each is exactly the one that was looked at.
BUILDKIT = (
    "moby/buildkit:buildx-stable-1"
    "@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c"
)
COSIGN = (
    "ghcr.io/sigstore/cosign/cosign:v3.1.7"
    "@sha256:14c59b6bf8c81a92558aef3628978860e0ca4997797cff8d1bb363d61266134d"
)
SYFT = (
    "ghcr.io/anchore/syft:v1.58.0"
    "@sha256:1be4f32a53fdf0e20751603b88a26853044648089a017cc5cad7f5778a9fda03"
)
TRIVY = (
    "ghcr.io/aquasecurity/trivy:0.77.0"
    "@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"
)

Tell = Callable[[str], None]


class PublishError(Exception):
    pass


@dataclass(frozen=True)
class Item:
    """One image or chart under its final name."""

    kind: str
    name: str
    version: str
    # What it was made from: the hash of a release, or a digest of the files.
    content: str
    far: str
    digest: str = ""

    @property
    def exact(self) -> str:
        return f"{self.far}@{self.digest}"

    @property
    def named(self) -> str:
        return f"{self.far}:{self.version}"


class Toolbox:
    """Runs Cosign, Syft and Trivy in containers, with one folder of this computer."""

    def __init__(self, work: Path) -> None:
        self.work = work
        # Docker may keep passwords in a program that does not exist in a container. Those that are
        # in the file, as on a build server, go along.
        home = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
        known: dict[str, Any] = {}
        if (home / "config.json").exists():
            known = json.loads((home / "config.json").read_text(encoding="utf-8"))
        signed_in = {name: each for name, each in known.get("auths", {}).items() if "auth" in each}
        (work / "config.json").write_text(json.dumps({"auths": signed_in}), encoding="utf-8")

    def run(self, tool: str, *arguments: str) -> str:
        options = [
            "--rm",
            "--quiet",
            "--network=host",
            f"--volume={self.work}:/work",
            "--workdir=/work",
        ]
        options += [
            "--env=HOME=/work",
            "--env=TMPDIR=/work",
            "--env=DOCKER_CONFIG=/work",
            "--env=COSIGN_PASSWORD",
        ]
        if tool == COSIGN:
            # GitHub Actions gives them to a job that may say who it is.
            options += [
                "--env=ACTIONS_ID_TOKEN_REQUEST_URL",
                "--env=ACTIONS_ID_TOKEN_REQUEST_TOKEN",
            ]
        if sys.platform != "win32":
            options.append(f"--user={os.getuid()}:{os.getgid()}")
        return docker("run", *options, tool, *arguments)


class Signer:
    """Signs with a key, or in GitHub Actions with the name of the workflow and no key at all."""

    def __init__(self, tools: Toolbox, key: Path | None, environment: Mapping[str, str]) -> None:
        self._tools = tools
        if key:
            try:
                shutil.copy(key, tools.work / "cosign.key")
            except OSError as error:
                raise PublishError(f"{key}: cannot read the key: {error.strerror}") from error
            # An empty list of services: nothing about it goes to a public log.
            tools.run(COSIGN, "signing-config", "create", "--out=no-services.json")
            tools.run(COSIGN, "public-key", "--key=cosign.key", "--outfile=cosign.pub")
            self._sign = ["--key=cosign.key", "--signing-config=no-services.json"]
            self._trust = ["--key=cosign.pub", "--rekor-threshold=0"]
            return
        workflow = environment.get("GITHUB_WORKFLOW_REF", "").partition("@")[0]
        if not workflow or "ACTIONS_ID_TOKEN_REQUEST_URL" not in environment:
            raise PublishError("outside a GitHub workflow with id-token: write, name a --key")
        server = environment.get("GITHUB_SERVER_URL", "https://github.com")
        name = re.escape(f"{server}/{workflow}")
        self._sign = []
        self._trust = [
            f"--certificate-identity-regexp=^{name}@refs/tags/v[0-9.]+$",
            f"--certificate-oidc-issuer={ISSUER}",
        ]

    def sign(self, item: Item) -> None:
        # Each platform too, because a cluster may ask for one of them by digest.
        every = ["--recursive"] if item.kind == "image" else []
        self._tools.run(COSIGN, "sign", "--yes", *every, *self._sign, item.exact)

    def attest(self, exact: str, sbom: Path) -> None:
        self._tools.run(
            COSIGN, "attest", "--yes", "--type=spdxjson", f"--predicate={sbom.name}",
            *self._sign, exact,
        )  # fmt: skip

    def sign_file(self, name: str) -> None:
        bundle = f"--bundle={name}.sigstore.json"
        self._tools.run(COSIGN, "sign-blob", "--yes", bundle, *self._sign, name)

    def verify(self, exact: str) -> None:
        self._tools.run(COSIGN, "verify", *self._trust, exact)


def publish(
    agents: Path, registry: str, out: Path, tag: str | None, key: Path | None, tell: Tell
) -> None:
    """Everything that can be refused is refused before anything is pushed under its name."""
    version = forge_version()
    if tag is not None and tag != f"v{version}":
        raise PublishError(f"the tag {tag} does not fit version {version} in pyproject.toml")
    if out.exists():
        raise PublishError(f"{out} is there already")
    specs = sorted(agents.glob("*/agent.yaml"))
    if not specs:
        raise PublishError(f"there is no agent in {agents}")
    releases = [(spec.parent, _ready(spec)) for spec in specs]
    with tempfile.TemporaryDirectory() as name:
        tools = Toolbox(Path(name))
        signer = Signer(tools, key, os.environ)
        press = Press(registry.rstrip("/"), tools, signer, tell)
        items = press.images(releases, version)
        sboms = press.inspect(items)
        charts = press.charts(version)
        for item in items:
            press.release(item, sboms[item.named])
        for item in [*items, *charts]:
            signer.verify(item.named)
        files = [*(path for found in sboms.values() for _, path in found)]
        for folder, release in releases:
            copy = tools.work / f"{release.spec.name}-{release.spec.version}.lock"
            files.append(Path(shutil.copy(lock_path(folder, release.spec.version), copy)))
        files.append(_manifest(tools.work / "release.json", version, [*items, *charts]))
        files.append(_checksums(tools.work / "checksums.txt", files))
        signer.sign_file("checksums.txt")
        files.append(tools.work / "checksums.txt.sigstore.json")
        out.mkdir(parents=True)
        for path in files:
            shutil.copy(path, out)
    tell(f"published {version}: {len(items)} images, {len(charts)} charts, files in {out}")


class Press:
    def __init__(self, registry: str, tools: Toolbox, signer: Signer, tell: Tell) -> None:
        self._registry = f"{registry}/agent-factory"
        self._tools = tools
        self._signer = signer
        self._tell = tell
        # Names that were there before, so they are neither signed nor moved.
        self._there: set[str] = set()

    def images(self, releases: list[tuple[Path, Release]], version: str) -> list[Item]:
        wanted = [
            Item(
                "image",
                release.spec.name,
                release.spec.version,
                release.hash,
                f"{self._registry}/{release.spec.name}",
            )
            for _, release in releases
        ]
        with router_context() as (router, digest):
            wanted.append(Item("image", "router", version, digest, f"{self._registry}/router"))
            # All of them first, so that a taken name stops the release before a long build.
            found = {item.name: self.published(item) for item in wanted}
            done = []
            for item, source in zip(wanted, [*releases, None], strict=True):
                if there := found[item.name]:
                    self._tell(f"{item.name} {item.version} is published already")
                    done.append(there)
                elif source is None:
                    done.append(self._build(item, router))
                else:
                    folder, release = source
                    with release_context(folder, release) as context:
                        done.append(self._build(item, context, package_name(release.spec)))
        return done

    def published(self, item: Item) -> Item | None:
        """What has this name already, if it is the same and signed by us."""
        raw = _look_up(item.named)
        if raw is None:
            return None
        there = _at(item, raw)
        if item.kind == "chart":
            content = json.loads(raw).get("annotations", {}).get(CONTENT)
        else:
            content = _label(there.exact)
        try:
            self._signer.verify(there.exact)
        except DeployError as error:
            if item.kind == "chart":
                # Helm gives a chart its name before it can be signed. Ours takes its place.
                return None
            raise PublishError(f"{item.named} exists, but is not signed by us: {error}") from error
        if content != item.content:
            raise PublishError(
                f"{item.named} is published already and holds something else: raise the version"
            )
        self._there.add(item.named)
        return there

    def _build(self, item: Item, context: Path, package: str = "") -> Item:
        self._tell(f"building {item.name} {item.version} for {' and '.join(PLATFORMS)}")
        _ensure_builder()
        said = self._tools.work / "build.json"
        docker(
            "buildx", "build", f"--builder={BUILDER}", f"--platform={','.join(PLATFORMS)}",
            f"--output=type=image,name={item.far},push-by-digest=true,name-canonical=true,push=true",
            # Syft and Cosign say the same with a signature.
            "--provenance=false", f"--metadata-file={said}",
            *build_options(item.content, package), str(context),
        )  # fmt: skip
        return _with(item, json.loads(said.read_text())["containerimage.digest"])

    def inspect(self, items: list[Item]) -> dict[str, list[tuple[str, Path]]]:
        """Scan every platform of every image, and list what is in it."""
        self._tell("scanning the images")
        self._tools.run(TRIVY, "image", "--cache-dir=trivy", "--download-db-only", "--quiet")
        parts = [(item, *part) for item in items for part in _platforms(item)]
        with ThreadPoolExecutor(3) as several:
            known = list(several.map(lambda part: self.scan(part[2]), parts))
            lists = list(several.map(lambda part: self._list(*part), parts))
        if problems := sorted({problem for each in known for problem in each}):
            raise PublishError(
                "there is a fix for these known weaknesses:\n  " + "\n  ".join(problems)
            )
        found: dict[str, list[tuple[str, Path]]] = {item.named: [] for item in items}
        for (item, _, exact), path in zip(parts, lists, strict=True):
            found[item.named].append((exact, path))
        return found

    def scan(self, exact: str) -> list[str]:
        """Serious known weaknesses that an update would remove."""
        said = self._tools.run(
            TRIVY, "image", "--cache-dir=trivy", "--skip-db-update", "--cache-backend=memory",
            "--image-src=remote", "--scanners=vuln", "--ignore-unfixed",
            "--severity=HIGH,CRITICAL", "--format=json", "--quiet", exact,
        )  # fmt: skip
        return [
            f"{each['Severity']} {each['VulnerabilityID']} in {each['PkgName']} "
            f"{each['InstalledVersion']}, fixed in {each['FixedVersion']}"
            for target in json.loads(said).get("Results") or []
            for each in target.get("Vulnerabilities") or []
        ]

    def _list(self, item: Item, platform: str, exact: str) -> Path:
        path = f"{item.name}-{item.version}-{platform.replace('/', '-')}.spdx.json"
        self._tools.run(SYFT, "scan", f"registry:{exact}", f"--output=spdx-json={path}")
        return self._tools.work / path

    def charts(self, version: str) -> list[Item]:
        done = []
        for name in CHART_NAMES:
            with _packed(name, version) as (folder, content):
                item = Item("chart", name, version, content, f"{self._registry}/charts/{name}")
                if there := self.published(item):
                    done.append(there)
                    continue
                self._tell(f"pushing the chart {name} {version}")
                run("helm", "package", str(folder), f"--destination={self._tools.work}")
                plain = (
                    ["--plain-http"] if re.match(r"(127\.0\.0\.1|localhost)[:/]", item.far) else []
                )
                archive = self._tools.work / f"{name}-{version}.tgz"
                run("helm", "push", str(archive), f"oci://{self._registry}/charts", *plain)
                raw = _look_up(item.named)
                if raw is None or json.loads(raw)["annotations"].get(CONTENT) != content:
                    raise PublishError(f"{item.named} is not what was pushed")
                done.append(_at(item, raw))
                self._signer.sign(done[-1])
        return done

    def release(self, item: Item, sboms: list[tuple[str, Path]]) -> None:
        """Sign an image, and only then give it its name."""
        if item.named in self._there:
            return
        self._tell(f"signing {item.name} {item.version}")
        self._signer.sign(item)
        for exact, sbom in sboms:
            self._signer.attest(exact, sbom)
        docker("buildx", "imagetools", "create", f"--tag={item.named}", item.exact)
        raw = _look_up(item.named)
        if raw is None or _at(item, raw).digest != item.digest:
            raise PublishError(f"{item.named} is not what was signed")


def forge_version() -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(project["project"]["version"])


def _ready(spec: Path) -> Release:
    release = locked(spec)
    if old := outdated(design(spec)):
        raise LockError(f"{', '.join(old)} not up to date: run forge generate first")
    return release


def _with(item: Item, digest: str) -> Item:
    return Item(item.kind, item.name, item.version, item.content, item.far, digest)


def _at(item: Item, raw: str) -> Item:
    """A digest is nothing but the hash of the manifest."""
    return _with(item, f"sha256:{hashlib.sha256(raw.encode()).hexdigest()}")


def _look_up(name: str) -> str | None:
    """The manifest behind a name, or nothing if there is none."""
    try:
        return docker("buildx", "imagetools", "inspect", "--raw", name)
    except DeployError as error:
        # Anything else, such as a registry that is down, does not mean that the name is free.
        if re.search(r": not found$", str(error)):
            return None
        raise


def _platforms(item: Item) -> list[tuple[str, str]]:
    raw = docker("buildx", "imagetools", "inspect", "--raw", item.exact)
    found = {
        f"{each['platform']['os']}/{each['platform']['architecture']}": each["digest"]
        for each in json.loads(raw)["manifests"]
    }
    if sorted(found) != sorted(PLATFORMS):
        raise PublishError(f"{item.named} is for {', '.join(found)}, not {', '.join(PLATFORMS)}")
    return [(platform, f"{item.far}@{digest}") for platform, digest in found.items()]


def _label(exact: str) -> str | None:
    said: Any = json.loads(
        docker("buildx", "imagetools", "inspect", "--format={{json .Image}}", exact)
    )
    labels = {
        ((each.get("config") or {}).get("Labels") or {}).get(LABEL)
        for each in (said.values() if "config" not in said else [said])
    }
    return labels.pop() if len(labels) == 1 else None


def _ensure_builder() -> None:
    try:
        docker("buildx", "inspect", BUILDER)
    except DeployError:
        docker(
            "buildx", "create", f"--name={BUILDER}", "--driver=docker-container",
            f"--driver-opt=image={BUILDKIT},network=host",
        )  # fmt: skip


@contextmanager
def _packed(name: str, version: str) -> Iterator[tuple[Path, str]]:
    """A copy of a chart that knows its version and what it was made from."""
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(shutil.copytree(CHARTS / name, Path(temporary) / name))
        about = folder / "Chart.yaml"
        chart = yaml.safe_load(about.read_text(encoding="utf-8")) | {"version": version}
        about.write_text(yaml.safe_dump(chart), encoding="utf-8", newline="\n")
        digest = hashlib.sha256()
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
                digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
        content = f"sha256:{digest.hexdigest()}"
        chart["annotations"] = {CONTENT: content}
        about.write_text(yaml.safe_dump(chart), encoding="utf-8", newline="\n")
        yield folder, content


def _manifest(path: Path, version: str, items: list[Item]) -> Path:
    data: dict[str, Any] = {"format": FORMAT, "version": version, "images": {}, "charts": {}}
    for item in items:
        data[f"{item.kind}s"][item.name] = {
            "name": item.named,
            "digest": item.digest,
            "content": item.content,
        }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _checksums(path: Path, files: list[Path]) -> Path:
    lines = [
        f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.name}\n"
        for file in sorted(files, key=lambda file: file.name)
    ]
    path.write_text("".join(lines), encoding="utf-8", newline="\n")
    return path
