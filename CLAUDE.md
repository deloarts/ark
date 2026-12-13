# ark

Ark is a backup sidecar for web apps. One container runs next to each app's Postgres and offers the app a small HTTP API on the internal network. The app tells Ark where its files live and how to back up; Ark dumps the database every night or on request, copies the files from every reported source into a content-addressed store with a manifest per run, optionally encrypts and pushes to a cloud bucket with object lock, tests a restore every week and reports through the API and a Docker healthcheck. A one-shot `ark-restore` service in the same image brings a backup back, started by stack variables so it works from Portainer without a shell. The output is a named volume per app that Resilio Sync copies one way to a NAS that keeps its own snapshots.

## Status

Before its first release: the interface in `docs/interface.md` is a draft of version 1.

## Where the rules live

| Topic | Guide | Rules |
| ----- | ----- | ----- |
| What Ark is, operation, the sync and NAS setup | `README.md` | |
| The interface for apps: deployment, HTTP API, sources, the pause during a move, pre-migration dumps, the settings tab, the one-shot restore, folder layout | `docs/interface.md` (point app agents here) | `contract` skill |
| Running Ark: install, keys, NAS copy, cloud tier, restore runbook, rotation | `docs/OPERATIONS.md` | |
| Releases and CI | `docs/RELEASING.md` | `docs/reference/releasing-ci.md` |

## Commands

- `make test` runs the unit tests; `make test-integration ARGS="-q tests/integration/test_x.py"` runs integration tests in the test image against a throwaway Postgres 18 and moto, removed afterwards. Run only the tests written or touched in a session, not the whole suite, unless the user asks.
- `make gates` runs ruff, the format check, mypy strict and the OpenAPI check. After changing an API model, `make api` rewrites `openapi/openapi.json`.
- `/audit [dimension|path]` and `/security-audit [scope]` run read-only audits and write their reports to `.audit/`.

When a rule you need is missing, add it to the matching skill (or the README when it explains a concept for humans), not here.

## Principles

1. **The apps depend on the interface, not on the code.** Every app pins an image tag and talks to Ark only through `docs/interface.md`: the env, the HTTP API, the backup folder and the restore command. Until `v1.0.0` the draft may change; after it, breaking changes get a new API version while the old one keeps working until every app has moved.
2. **Database first, then files, and nothing is ever overwritten.** Files are stored once under their SHA-256, so a changed file is a new content and an old one stays while a kept manifest names it. Pruning removes only what no kept manifest names.
3. **A file under its final name is complete.** Everything is written as `*.partial` and renamed once synced. Sync tools ignore `*.partial`.
4. **Never read a live volume of a database or object store.** Postgres goes through `pg_dump`, SeaweedFS and other buckets through their S3 API.
5. **Failure is visible without looking.** A failed or missing run turns the healthcheck unhealthy and shows in the API's status, which the app turns into a mail; the verify task on the NAS alerts even when the server is gone. Nothing fails silently.
6. **Keys never sit next to the backups, and the app cannot redirect them.** Encryption uses a public key only (age), so the server can write archives it cannot read. The recipient and the cloud destination come from Ark's env, never from the API.
7. **Ark works while the app does not.** It keeps the last configuration and sources it received and keeps backing up with them; the app is never on the path of a nightly run.
8. **A backup is only as good as its last restore.** The weekly restore test is part of the product, not an extra.

## Don't

1. Never add a "Co-Authored-By" (or any AI) trailer to commit messages, and never commit or push unprompted; wait for an explicit ask every time. Commit on a branch, not on `main`.
2. Never point tests or scripts at a real database, bucket or backup folder. Tests use a throwaway Postgres container and temporary directories, and remove what they started.
3. Never print or log a password, an access key or a key file's content, and never pass a password on a command line (`PGPASSWORD` and env files only).
4. Never write German in code, identifiers, comments, docstrings, log messages or docs; the repo language is English.
5. Never reference plan points, decision ids or local working notes in code comments or docs: code and docs must stand alone.

## Writing style for comments and docs

Docstrings and comments are precise and human readable, never padded: normal sentences with normal commas, no em dashes or dash-joined clauses, no bullet-style fragments. Say what the thing does and why it exists, then stop. In Markdown, every paragraph and every list item is one line: never break a line mid-sentence.

## Environment

A shell started from VS Code may carry another project's `VIRTUAL_ENV`; unset it before running this repo's Python tools.
