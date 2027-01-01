"""Publishes the real agents to a local registry, signed with a key made for this test.

Needs the registry: docker compose -f deploy/cluster/compose.yaml up -d --wait registry
"""

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import CliRunner, Result

from forge.apply.images import DeployError, Published, docker, run
from forge.cli import app
from forge.lock.release import current
from forge.publish import (
    COSIGN,
    PLATFORMS,
    TRIVY,
    Item,
    Press,
    PublishError,
    Signer,
    Toolbox,
    forge_version,
)

VERSION = forge_version()
FRAUD = current(Path("agents/fraud-triage/agent.yaml"))
AGENT = f"fraud-triage-{FRAUD.spec.version}"
# python:3.12.0-slim-bookworm, on a Debian of 2023.
OLD_IMAGE = "python@sha256:19a6235339a74eca01227b03629f63b6f5020abc21142436eced6ec3a9839a76"


@pytest.fixture(scope="module")
def patch() -> Iterator[pytest.MonkeyPatch]:
    with pytest.MonkeyPatch.context() as patch:
        yield patch


@pytest.fixture(scope="module")
def keys(tmp_path_factory: pytest.TempPathFactory, patch: pytest.MonkeyPatch) -> Path:
    """Two key pairs, of which only the first one is ours."""
    patch.setenv("COSIGN_PASSWORD", "only for this test")
    folder = tmp_path_factory.mktemp("keys")
    for name in ("ours", "other"):
        Toolbox(folder).run(COSIGN, "generate-key-pair", f"--output-key-prefix={name}")
    return folder


@pytest.fixture(scope="module")
def registry() -> str:
    """A corner of the registry that nobody has used before."""
    return f"127.0.0.1:28500/{uuid4().hex[:12]}"


def publish(registry: str, out: Path, key: Path) -> Result:
    options = [f"--registry={registry}", f"--out={out}", f"--key={key}", f"--tag=v{VERSION}"]
    return CliRunner().invoke(app, ["publish", *options])


@pytest.fixture(scope="module")
def files(registry: str, keys: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("release") / "dist"
    done = publish(registry, out, keys / "ours.key")
    assert done.exit_code == 0, done.output
    return out


def verify(keys: Path, name: str, *command: str, key: str = "ours") -> str:
    return Toolbox(keys).run(COSIGN, *command, f"--key={key}.pub", "--rekor-threshold=0", name)


def exact(files: Path, kind: str = "images") -> dict[str, str]:
    """Every image or chart by digest, as release.json says."""
    data = json.loads((files / "release.json").read_text())
    return {
        name: f"{each['name'].rpartition(':')[0]}@{each['digest']}"
        for name, each in data[kind].items()
    }


def test_every_image_and_chart_is_signed(files: Path, keys: Path) -> None:
    data = json.loads((files / "release.json").read_text())
    assert set(data["images"]) == {"fraud-triage", "sanctions-check", "router"}
    assert set(data["charts"]) == {"release", "router"}
    for each in [*data["images"].values(), *data["charts"].values()]:
        said = verify(keys, each["name"], "verify")
        assert each["digest"] in said
        with pytest.raises(DeployError):
            verify(keys, each["name"], "verify", key="other")


def test_images_are_made_for_both_kinds_of_processor(files: Path, keys: Path) -> None:
    for name in ("fraud-triage", "sanctions-check", "router"):
        far = exact(files)[name]
        index = json.loads(docker("buildx", "imagetools", "inspect", "--raw", far))
        platforms = [each["platform"] for each in index["manifests"]]
        found = [f"{each['os']}/{each['architecture']}" for each in platforms]
        assert sorted(found) == sorted(PLATFORMS)
        for each in index["manifests"]:
            # A cluster may ask for one platform only. That has a signature of its own.
            verify(keys, f"{far.partition('@')[0]}@{each['digest']}", "verify")


def test_what_is_in_an_image_is_listed_and_signed(files: Path, keys: Path) -> None:
    far = exact(files)["fraud-triage"]
    index = json.loads(docker("buildx", "imagetools", "inspect", "--raw", far))
    for platform, each in zip(PLATFORMS, index["manifests"], strict=True):
        one = f"{far.partition('@')[0]}@{each['digest']}"
        verify(keys, one, "verify-attestation", "--type=spdxjson")
        assert "{os}/{architecture}".format(**each["platform"]) == platform
        name = f"{AGENT}-{platform.replace('/', '-')}.spdx.json"
        parts = json.loads((files / name).read_text(encoding="utf-8"))["packages"]
        assert {"langgraph", "psycopg"} <= {part["name"] for part in parts}


def test_files_are_covered_by_one_signature(files: Path, keys: Path) -> None:
    lines = (files / "checksums.txt").read_text().splitlines()
    sums = dict(line.split("  ")[::-1] for line in lines)
    there = {path.name for path in files.iterdir()}
    assert there - set(sums) == {"checksums.txt", "checksums.txt.sigstore.json"}
    assert f"{AGENT}.lock" in sums
    for name, digest in sums.items():
        assert hashlib.sha256((files / name).read_bytes()).hexdigest() == digest

    for name in ("checksums.txt", "checksums.txt.sigstore.json"):
        (keys / name).write_bytes((files / name).read_bytes())
    command = ("verify-blob", "--bundle=checksums.txt.sigstore.json")
    verify(keys, "checksums.txt", *command)
    (keys / "checksums.txt").write_text("changed")
    with pytest.raises(DeployError):
        verify(keys, "checksums.txt", *command)


def test_a_published_release_can_be_found_by_its_hash(files: Path, registry: str) -> None:
    other = FRAUD.model_copy(update={"code": {"runtime": "changed"}})

    assert docker("pull", "--quiet", exact(files)["fraud-triage"])
    assert Published(registry).find_image(FRAUD) is not None
    assert Published(registry).find_image(other) is None


def test_a_second_run_changes_nothing(
    files: Path, keys: Path, registry: str, tmp_path: Path
) -> None:
    done = publish(registry, tmp_path / "dist", keys / "ours.key")

    assert done.exit_code == 0, done.output
    assert "building" not in done.output
    for kind in ("images", "charts"):
        assert exact(tmp_path / "dist", kind) == exact(files, kind)


@pytest.fixture
def press(registry: str, keys: Path, tmp_path: Path) -> Press:
    tools = Toolbox(tmp_path)
    return Press(registry, tools, Signer(tools, keys / "ours.key", {}), print)


@pytest.fixture
def item(registry: str) -> Item:
    far = f"{registry}/agent-factory/fraud-triage"
    return Item("image", "fraud-triage", FRAUD.spec.version, FRAUD.hash, far)


def test_a_published_version_is_never_replaced(files: Path, press: Press, item: Item) -> None:
    assert press.published(item)
    with pytest.raises(PublishError, match="holds something else: raise the version"):
        press.published(replace(item, content="sha256:other"))


def test_an_image_that_somebody_else_put_there_is_refused(
    files: Path, press: Press, item: Item, registry: str
) -> None:
    fake = replace(item, far=f"{registry}/fake")
    # The same content, so only the signature is missing.
    docker("buildx", "imagetools", "create", f"--tag={fake.named}", item.named)

    with pytest.raises(PublishError, match="not signed by us"):
        press.published(fake)


def test_a_registry_that_is_down_does_not_look_empty(press: Press, item: Item) -> None:
    assert press.published(replace(item, version="9.9.9")) is None
    with pytest.raises(DeployError):
        press.published(replace(item, far="127.0.0.1:1/nobody"))


def test_known_weaknesses_are_found(press: Press, tmp_path: Path) -> None:
    Toolbox(tmp_path).run(TRIVY, "image", "--cache-dir=trivy", "--download-db-only", "--quiet")
    found = press.scan(OLD_IMAGE)

    assert any("CRITICAL CVE-" in each and "fixed in" in each for each in found)


def test_a_published_chart_is_the_one_of_this_repository(files: Path, tmp_path: Path) -> None:
    far = json.loads((files / "release.json").read_text())["charts"]["release"]["name"]
    name = f"oci://{far.rpartition(':')[0]}"
    options = (f"--version={VERSION}", "--plain-http", f"--destination={tmp_path}", "--untar")
    run("helm", "pull", name, *options)

    for path in Path("deploy/helm/release/templates").iterdir():
        assert (tmp_path / "release" / "templates" / path.name).read_text() == path.read_text()
