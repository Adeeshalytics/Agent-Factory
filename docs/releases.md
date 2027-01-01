# Releases

## The check on a pull request

Every pull request gets a comment that says whether its agents can replace their last releases. The check fails if they
cannot. The same on your computer, against `main`:

```sh
uv run forge review origin/main
```

It applies the [upgrade rules](upgrade-rules.md) and, if those cannot decide, runs the scenarios on both releases. It
exits like `forge plan`: 0 if safe, 2 if blocked, 3 on warnings.

- Only the locks on the target branch count as released. A branch that adds two locks is still compared with the last
  one that was merged.
- A lock that was changed or removed is blocked.
- Warnings are shown and do not fail the check. Neither does an agent that is gone.
- A breaking release can run [next to the old one](upgrade-rules.md#what-forge-apply-does). Say so with the label
  `side-by-side`, which lets through everything that is safe in that case. The version still has to be a major one. The
  label stays when more is pushed, so look at the comment again.
- A pull request from a fork gets no comment, because its code runs without any right to write. The result is in the
  summary of the run.

The check runs the rules of the pull request itself, so a change to `forge/` or to the workflow needs a reviewer. GitHub
only refuses to merge if the repository requires the check `upgrade check`.

## Publish a release

Set `version` in `pyproject.toml`, merge that, and push a tag of the same version:

```sh
git tag v0.1.0 && git push origin v0.1.0
```

The workflow runs every test, then `forge publish`:

1. It stops if the commit is not on `main`, the tag does not fit the version, or an agent is not locked.
2. It builds the image of each agent and of the router for x86 and ARM, and pushes them without a name.
3. It scans them with Trivy. A serious weakness that an update would fix stops the release.
4. It lists what is in them with Syft (SPDX), and pushes and signs the charts.
5. It signs the images and their lists with Cosign. Only then do the images get their names, so every image with a name
   has been scanned and signed.
6. It adds the lists, the lock files and signed checksums to the GitHub release.

A published version is never replaced. If nothing in an agent has changed since, its image is used again. If the scan
finds something in it, raise the patch version of the agent, which builds a new one. If the run stops halfway, start it
again.

The charts need the values that `forge apply` works out. They are published for an installation without this repository.

## Check a release

Nothing has been published yet. After the first tag, this is how to check it. The signature names the workflow and the tag that made the image. There is no key that could be stolen:

```sh
cosign verify ghcr.io/adeeshalytics/agent-factory/fraud-triage:2.4.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/Adeeshalytics/Agent-Factory/\.github/workflows/release\.yml@refs/tags/v'
```

For the files of the GitHub release:

```sh
cosign verify-blob checksums.txt --bundle checksums.txt.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/Adeeshalytics/Agent-Factory/\.github/workflows/release\.yml@refs/tags/v'
sha256sum --check checksums.txt
```

`forge apply` does not check signatures. It builds its own images.

What a signature does not say: that the code is good, or that a dependency is honest. Whoever may push a tag can
publish, but only what is on `main`, and every signature is in a public log.

## Publish somewhere else

Outside GitHub Actions there is no workflow to name, so use a key from `cosign generate-key-pair`, with its password in
`COSIGN_PASSWORD`. Nothing is sent to the public log then:

```sh
uv run forge publish --registry registry.example/team --out dist --key cosign.key
cosign verify registry.example/team/agent-factory/router:0.1.0 --key cosign.pub --rekor-threshold=0
```

It needs Docker with [buildx](https://docs.docker.com/build/building/multi-platform/) for both platforms and `helm` 4.
