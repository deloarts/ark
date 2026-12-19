# Releasing

How Ark is versioned and released. The CI and workflow details are in [reference/releasing-ci.md](reference/releasing-ci.md).

- [1 Versioning](#1-versioning)
- [2 The flow](#2-the-flow)
- [3 The CHANGELOG](#3-the-changelog)
- [4 What Dependabot does not cover](#4-what-dependabot-does-not-cover)
- [5 Platforms](#5-platforms)

## 1 Versioning

Ark has one version, `X.Y.Z`, kept in `pyproject.toml` and reported as `ark_version` by `GET /v1/status`. A release publishes the image `ghcr.io/deloarts/ark` as `vX.Y.Z`, `vX.Y` and `latest`. Apps pin `vX.Y`, so they receive patches with `docker compose pull` and move to a new minor deliberately.

The version describes what an app and an operator can see: the env, the HTTP API, the backup folder layout and the restore and verify commands, as [interface.md](interface.md) describes them. Internal changes never decide the level on their own.

**Before 1.0.0** the interface is a draft. A minor release may change anything an app can see, and its CHANGELOG section says what an app has to change. A patch release only fixes and never changes the interface or the folder layout.

**From 1.0.0 on**, which is tagged once a first app runs on Ark end to end and the interface holds:

| Level | When |
| --- | --- |
| patch | Fixes. Nothing an app or an operator relies on changes. |
| minor | Additions an app may ignore: a new optional field, endpoint, source kind, trigger or problem code, a new env variable with a default. A new API version (`/v2`) is added in a minor while `/v1` keeps working. |
| major | Removes or breaks something an app relies on: dropping `/v1` once every app has moved, a required new env variable, a folder layout older versions cannot verify, a different supported Postgres major. |

Apps must tolerate unknown fields and unknown problem codes, which is what makes those additions minor.

Two rules hold at every level:

- **Every backup stays restorable.** A new version restores and verifies the backups every older version wrote. A change that cannot keep this is not released.
- **The NAS runs the same or a newer version.** `ark verify` on the NAS reads what the server writes, so a release that changes the folder layout says so, and the NAS's image is updated together with or before the server's.

## 2 The flow

Every change reaches `main` as a squash-merged pull request whose CI passed. A release is a pull request too:

1. `scripts/release_start.sh 0.2.0` branches `release/0.2.0` from an up-to-date `main`, sets the version in `pyproject.toml`, regenerates `openapi/openapi.json`, turns `[Unreleased]` in `CHANGELOG.md` into the version's section, commits and pushes.
2. Review the CHANGELOG section on the branch and open the pull request into `main`. CI runs on the branch push and on the pull request.
3. Merging it runs `.github/workflows/release.yml`. It checks the version and the CHANGELOG once more, builds the image natively for linux/amd64 and linux/arm64 and pushes it to GHCR as a release candidate, and runs the smoke test on both platforms: a full backup and restore of a throwaway database and folder. Only when that passes does it attest the image's provenance, publish the tested image as `v0.2.0`, `v0.2` and `latest`, tag the merge commit `v0.2.0` once the images are published, and create the GitHub release from the CHANGELOG section.

A release that fails before the publish step publishes nothing and creates no tag. Fix the cause in a new pull request and release again with the same or the next version. When the publish succeeds and a later job fails, the images carry the version but the commit has no tag or GitHub release yet: re-run the failed jobs of the workflow run, which only tag and create the release, since the guard accepts the version as long as its tag does not exist.

## 3 The CHANGELOG

Every change an operator or an app notices adds a line under `[Unreleased]` in its own pull request, in the sections of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/): Added, Changed, Deprecated, Removed, Fixed, Security. Write for the people who run Ark and for the agents of the apps that use it. A change to the interface names the endpoint, field, variable or path, and says what an app has to do.

## 4 What Dependabot does not cover

Dependabot updates the Python dependencies, the hashed Poetry requirements in `docker/poetry-requirements.txt`, the base image of `docker/ark.Dockerfile` and the GitHub Actions. Both `FROM` lines of the Dockerfile name the base image literally as `python:3.13-slim-trixie@sha256:<digest>`, the digest of the multi-arch index, because Dependabot reads only literal `FROM` lines (a build argument in `FROM` hides the image from it) in files whose name contains `Dockerfile`; it proposes a new digest when the tag is rebuilt and a new tag when Python moves on, and both lines must change together. These are updated by hand, with a CHANGELOG line:

- the Postgres 18 binaries, age and rclone inside the image. The Dockerfile does not pin their versions: Postgres 18 comes from the PGDG repository, age and rclone from Debian, so every build takes the newest package of each, and the build upgrades the base image's Debian packages to their newest security fixes. A release names the versions it ships in the CHANGELOG, read from the built image with `pg_dump --version`, `age --version` and `rclone version`;
- the matching `poetry.lock` after a new Poetry. CI and the image build install Poetry with every package it needs by hash from `docker/poetry-requirements.txt`, which Dependabot updates or which is regenerated with the `pip-compile` command named in `docker/poetry-requirements.in`; a pull request that moves Poetry to a new version also runs `poetry lock` with it;
- the images the CI, `make test-integration` and the smoke test start (`postgres:18`, `motoserver/moto`), pinned by digest in `ci.yml`, the `Makefile` and `scripts/smoke_release_images.sh`, since Dependabot does not read service images in workflows or images named in scripts; refresh a digest with `docker buildx imagetools inspect <image>:<tag>`;
- the gitleaks, actionlint and Trivy binaries the workflows download, each with its checksum.

The weekly image scan (`security-scan.yml`) opens an issue when the newest release carries a fixable HIGH or CRITICAL vulnerability; a patch release with rebuilt packages closes it.

## 5 Platforms

The image is built for linux/amd64 and linux/arm64, each natively on a runner of that platform; nothing is built or tested under QEMU. arm64 means 64-bit only: there is no 32-bit ARM image. The native arm64 runners are free for public repositories, which is why the repository and the GHCR package are public.
