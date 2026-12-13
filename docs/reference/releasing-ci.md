# Releasing and CI

The CI jobs, the release workflow, the scan and retention workflows and the release scripts. The concept is in [RELEASING.md](../RELEASING.md).

- [1 CI](#1-ci)
- [2 The release workflow](#2-the-release-workflow)
- [3 The smoke test](#3-the-smoke-test)
- [4 The security scan](#4-the-security-scan)
- [5 The GHCR retention workflow](#5-the-ghcr-retention-workflow)
- [6 Scripts](#6-scripts)

## 1 CI

`.github/workflows/ci.yml` runs on every pull request and on pushes to `release/**`. There is no path filter: every job runs for every change.

| Job (check name) | Runs |
| --- | --- |
| `checks` | `make gates` (ruff check and format, mypy strict, the OpenAPI snapshot check) and `make test` (the unit tests) on the runner's Python 3.13 |
| `tests (amd64)`, `tests (arm64)` | the whole suite, integration tests included, inside the Dockerfile's `test` target, natively on `ubuntu-latest` and `ubuntu-24.04-arm`, with a Postgres 18 and a moto S3 service container that the tests find through `ARK_TEST_PGHOST`, `ARK_TEST_PGPORT`, `ARK_TEST_PGUSER`, `ARK_TEST_PGPASSWORD`, `ARK_TEST_S3_ENDPOINT`, `ARK_TEST_S3_ACCESS_KEY` and `ARK_TEST_S3_SECRET_KEY` |
| `image (amd64)`, `image (arm64)` | builds the shipped `runtime` target for each platform without pushing, so a broken Dockerfile or a dependency without an arm64 wheel fails the PR |
| `repo-lint` | shellcheck over `scripts/*.sh` and actionlint over the workflows, with pinned versions |
| `gitleaks` | a secret scan over the full history with the pinned, checksum-verified binary, and a check that every tracked file starting with a shebang is committed executable |

The tests run inside the image so they exercise the Postgres 18 binaries, age and rclone that ship, on both platforms. moto stands in for an S3 provider because it implements versioning and object lock; MinIO no longer publishes images.

Every third-party action is pinned to a commit SHA with its version in a comment, and every job asks only for the permissions it needs.

A checkout on a file system without executable bits commits new scripts as `100644`. Mark them with `git update-index --chmod=+x <file>`; the `gitleaks` job fails otherwise.

## 2 The release workflow

`.github/workflows/release.yml` runs when a pull request from `release/X.Y.Z` is merged into `main`:

1. `guard` checks out the merge commit and runs `scripts/check_release_version.sh X.Y.Z`.
2. `images` builds the `runtime` target from the merge commit once per platform, linux/amd64 on `ubuntu-latest` and linux/arm64 on `ubuntu-24.04-arm`, with an SBOM and a full provenance statement attached by BuildKit, and pushes each build to `ghcr.io/deloarts/ark` by digest only, without a tag. It reads the layer cache the release branch's CI run wrote.
3. `manifest` joins the two platform digests into one image index under the candidate tag `sha-<commit>` and fails unless the index lists both platforms.
4. `resolve` pins the candidate by the digest of its image index, so every later job acts on exactly the image that was built.
5. `smoke` runs `scripts/smoke_release_images.sh` against that digest once per platform, each natively (section 3).
6. `attest` creates a signed provenance attestation for the digest with `actions/attest-build-provenance` and pushes it to the registry. Anyone can check it with `gh attestation verify oci://ghcr.io/deloarts/ark:vX.Y.Z --repo deloarts/ark`.
7. `publish` retags the tested digest as `vX.Y.Z`, `vX.Y` and `latest` with `docker buildx imagetools create --prefer-index=false` and checks that every tag names the tested digest.
8. `tag` tags the merge commit `vX.Y.Z` and pushes the tag, only after `publish` succeeded.
9. `github-release` creates the release with the CHANGELOG section as its notes and the image's digest.

A failure before `publish` publishes nothing and leaves no tag, so the release can run again with the same version. The candidate stays `sha-` only and the retention workflow removes it eventually. When `tag` or `github-release` fails after a successful `publish`, re-running the failed jobs completes the release; the image tags already name the tested digest.

## 3 The smoke test

`scripts/smoke_release_images.sh IMAGE [VERSION]` runs an image the way an app does:

1. It starts an empty Postgres 18 on a private Docker network, creates the `ark_backup` role with `pg_read_all_data` as an app's entrypoint would, and seeds three tables, one in a second schema and one with binary data. A folder of files becomes a `dir` source, with a nested path, a 5 MB file, a name with a space, a duplicate content and a `.partial` file.
2. It starts the image with throwaway secrets from an env file, the backup folder, a state volume and the files mounted read-only, and the API published on `127.0.0.1` only.
3. It checks that the container runs on the expected machine type, that the API refuses a request without the token, and that `GET /v1/status` reports API version 1 and the release's version.
4. It sends a configuration and the sources, triggers a manual run and a restore test and waits for both to succeed, then expects `GET /v1/health` to be healthy and `GET /v1/backups` to list the run.
5. It runs `verify --root /backups --max-age 26h` in a second container with only the backup folder mounted, as the NAS does.
6. It changes the database, stops Ark, runs `restore --list` and `restore <id> --yes --files-to /restored` with the owner's credentials from a restore env file, and compares the row counts, the kept `<db>_before_restore_*` database and every file with what was backed up.
7. It starts Ark again and expects it to become healthy.
8. It changes the database again and runs `restore-request` next to the running Ark, hardened like the `ark-restore` service (read-only root filesystem, a tmpfs on `/tmp`, no capabilities, `no-new-privileges`), with a generated `ARK_RESTORE_BACKUP`, `ARK_RESTORE_CONFIRM` and `ARK_RESTORE_REQUEST` and the files sent to a mounted target folder. It expects the journal to wait for the app, opens the database as an app's entrypoint does, compares the row counts and the files, and waits until `GET /v1/status` reports the restore `completed`.

Secrets reach the containers through env files and curl through a header file, never through a command line. Everything is removed afterwards, also on failure, which prints the containers' logs first. It needs docker, curl and python3, and runs locally against any image, a local build included. `SMOKE_PLATFORM=linux/arm64` runs it as arm64, which on an x86-64 host needs QEMU registered with Docker; CI never does that.

## 4 The security scan

`.github/workflows/security-scan.yml` runs every Tuesday and on demand. It scans both platforms of the newest release with the pinned Trivy binary for fixable HIGH and CRITICAL vulnerabilities. Findings open an issue labelled `security-scan`, or add a comment to the open one, and a clean scan closes it. Trivy runs as its release binary with a verified checksum, not through `trivy-action`, whose tags were rewritten in a supply chain attack in 2026.

## 5 The GHCR retention workflow

`.github/workflows/ghcr-retention.yml` runs `scripts/ghcr_retention.sh` every Monday. It keeps the newest 30 versions of the `ark` package whose tags all start with `sha-` and deletes the older ones together with their platform and attestation manifests. A version that carries a release tag is never deleted. Started by hand, it is a dry run unless that box is cleared, and it runs only on `main`; started from another branch, the job is skipped. Deleting needs the Admin role for the repository on the package.

## 6 Scripts

| Script | Does |
| --- | --- |
| `scripts/release_start.sh X.Y.Z` | branches, sets the version with `poetry version`, regenerates the OpenAPI document with `make api`, opens the CHANGELOG section, commits and pushes |
| `scripts/check_release_version.sh X.Y.Z` | the release guard, shared by the workflow and `release_start.sh`: an `X.Y.Z` version, `pyproject.toml` carrying it, a CHANGELOG section, no existing tag, and a version above every release tag |
| `scripts/smoke_release_images.sh IMAGE [VERSION]` | the release smoke test (section 3) |
| `scripts/ghcr_retention.sh OWNER [PACKAGE...]` | deletes old `sha-` candidate images, used by the retention workflow |
