"""Scales releases to 0 that have been replaced and have no case left.

The table says which ones, not the state of a pod: one that has crashed must come back.
"""

import os
import ssl
from pathlib import Path

import httpx
import psycopg

ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def retired(database: str, agent: str) -> set[str]:
    with psycopg.connect(database) as db:
        rows = db.execute(
            "SELECT release FROM releases WHERE agent = %s AND state = 'retired'", [agent]
        ).fetchall()
    return {str(row[0]) for row in rows}


def scale_down(cluster: httpx.Client, agent: str, over: set[str]) -> list[str]:
    selector = f"agent-factory/agent={agent},agent-factory/part=release"
    found = cluster.get("/deployments", params={"labelSelector": selector})
    done = []
    for each in found.raise_for_status().json()["items"]:
        version = each["metadata"]["labels"]["app.kubernetes.io/version"]
        if version in over and each["spec"]["replicas"] > 0:
            cluster.patch(
                f"/deployments/{each['metadata']['name']}/scale",
                json={"spec": {"replicas": 0}},
                headers={"Content-Type": "application/merge-patch+json"},
            ).raise_for_status()
            done.append(version)
    return done


def main() -> None:
    namespace = (ACCOUNT / "namespace").read_text()
    cluster = httpx.Client(
        base_url=f"https://kubernetes.default.svc/apis/apps/v1/namespaces/{namespace}",
        headers={"Authorization": f"Bearer {(ACCOUNT / 'token').read_text()}"},
        verify=ssl.create_default_context(cafile=str(ACCOUNT / "ca.crt")),
        timeout=30,
        trust_env=False,
    )
    agent = os.environ["AGENT"]
    for version in scale_down(cluster, agent, retired(os.environ["DATABASE_URL"], agent)):
        print(f"{agent} {version} has no case left and was scaled to 0")


if __name__ == "__main__":
    main()
