# Ark interface for apps

This document is for the people and agents who connect an app to Ark. It says what the app deploys, what it must implement and what it may rely on. Ark's own implementation rules live in `.claude/skills/contract/SKILL.md`; when the two disagree, this document is right and the skill is fixed.

**State: draft of version 1.** Until `v1.0.0` is tagged, names and shapes may still change. After that, every change an app can see is announced in the changelog, and breaking changes get a new API version (`/v2`) while `/v1` keeps working until every app has moved.

- [1 What Ark does for an app](#1-what-ark-does-for-an-app)
- [2 Responsibilities and trust](#2-responsibilities-and-trust)
- [3 Deployment](#3-deployment)
- [4 HTTP API](#4-http-api)
- [5 Sources and the live switch of the data host](#5-sources-and-the-live-switch-of-the-data-host)
- [6 Entrypoint duties: the database role, sources and the pre-migration dump](#6-entrypoint-duties-the-database-role-sources-and-the-pre-migration-dump)
- [7 The settings tab](#7-the-settings-tab)
- [8 Restore](#8-restore)
- [9 Backup folder layout](#9-backup-folder-layout)
- [10 The cloud tier](#10-the-cloud-tier)
- [11 Off-site copy and monitoring](#11-off-site-copy-and-monitoring)
- [12 Checklist for an app](#12-checklist-for-an-app)

## 1 What Ark does for an app

One Ark container runs next to each app. Every night, and whenever the app asks, it:

1. copies every file of every source the app reported that it does not hold yet, storing each content once under its SHA-256;
2. dumps the app's Postgres database (`pg_dump -Fc --no-owner --no-acl`) inside one exported snapshot, and counts the rows of every table in that same snapshot;
3. lists the sources again, copies what appeared during the dump, and writes a manifest that maps the app's paths to their hashes, so every file the dump can reference is held;
4. encrypts dump, manifest and new contents as they are written when an age recipient is configured (always for the cloud tier), and writes a plaintext index of the run;
5. pushes the new archives and contents to the optional cloud tier;
6. prunes what no kept backup needs;
7. records the run.

Once a week the scheduled run also restores its dump into a throwaway Postgres inside Ark's container, compares the row counts and checks every content of the manifest, so a backup is known to restore before it is needed.

**Postgres 18 only.** Ark ships with Postgres 18 client and server binaries and backs up Postgres 18 servers. A source database of any other major version makes every run fail with `postgres_unsupported`. An app moves to Postgres 18 before it connects to Ark.

Redis and other caches are not backed up. An app must be able to rebuild them from its database.

## 2 Responsibilities and trust

| | The app | Ark |
| --- | --- | --- |
| Where the data lives (provider, bucket, folder) | owns it, switches it at runtime, reports it to Ark | reads from it with read-only access |
| The database connection | owns it, creates Ark's read-only role on every start | gets the role through env |
| Schedule, retention, restore test day | edits them in its settings tab | owns, validates and stores them |
| Encryption recipient, cloud destination and its credentials | shows them, cannot change them | takes them from its env keys only |
| Pre-migration dump | decides whether one is needed, asks Ark for it | takes it |
| Running backups, restore tests, pruning | shows the result, alerts on problems | does it, also while the app is down |
| Restore | tells its users, restarts its backend afterwards | takes over the database, restores it and the files |

Three rules follow and are the reason the interface looks the way it does:

- **The app is the only one that always knows where its data is.** It tells Ark on start, on every change and periodically (section 5). Ark never reads the app's settings or tables to find out.
- **Ark keeps working when the app does not.** It stores the last configuration and sources it received and keeps backing up with them. Without any configuration it still dumps the database every night with its env and reports `not_configured`.
- **Nothing the app can send redirects or re-keys the backups.** The age recipient and the cloud destination come from Ark's env keys, which only the server's operator edits. A compromised app or admin session can change when and how long Ark keeps backups, within floors Ark enforces, but cannot make Ark send a backup somewhere else or encrypt it for someone else.

Ark's keys live in the app's env file ([README](../README.md#env-keys)), because some installations are run from Portainer, which keeps exactly one env file per stack. The app's backend loads that file, so it can **read** Ark's keys, though not change them. Most of them it holds anyway or they are harmless: the token, the role's password, the owner's credentials, the public recipient, and `ARK_SECRET_KEY`, which only protects source credentials the app sent itself and which sit in a volume the backend cannot reach. Two matter:

- **The cloud key.** A compromised app could upload junk to the bucket or hide backups behind delete markers. It cannot destroy a locked version, so the cloud tier's protection rests on the object lock, not on keeping the key from the app. It can upload a newer version of a backup's index; a restore from the cloud therefore takes the index version Ark recorded in `/state`, one the operator pins, or with `ARK_TRUSTED_SIGNING_KEYS` the newest version Ark signed (section 10).
- **`RESTORE_AGE_IDENTITY`.** While it is set, the app could decrypt what it can reach, which with the cloud key is every backup in the bucket. On installations without a shell, prefer unencrypted local archives (the NAS copy and its snapshots are the protected copy, the cloud tier is always encrypted), so the identity never has to be on the server, and restore from the cloud on a trusted machine.

## 3 Deployment

Ark runs as a service in the app's own compose project. Its port is never published. It sits on the app's internal network, and on a second network with a route out when the cloud tier or an external source is used (an internal network with `internal: true` has none). Every volume is a named volume, so an installation needs no folder prepared on the host and works when the server is run from Portainer without a shell.

```yaml
services:
  ark:
    image: ghcr.io/deloarts/ark:<version>
    restart: unless-stopped
    # Ark writes only to its volumes and /tmp.
    read_only: true
    tmpfs: [/tmp]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    # Ark's keys by name from the app's env file (README, "Env keys"), never the whole file,
    # so Ark does not hold the app's own secrets.
    environment:
      ARK_APP: myapp
      ARK_TOKEN: ${ARK_TOKEN:?ARK_TOKEN is not set}
      ARK_TOKEN_PREVIOUS: ${ARK_TOKEN_PREVIOUS:-}
      ARK_SECRET_KEY: ${ARK_SECRET_KEY:?ARK_SECRET_KEY is not set}
      ARK_SECRET_KEY_PREVIOUS: ${ARK_SECRET_KEY_PREVIOUS:-}
      ARK_AGE_RECIPIENT: ${ARK_AGE_RECIPIENT:-}
      ARK_CLOUD_ENDPOINT: ${ARK_CLOUD_ENDPOINT:-}
      ARK_CLOUD_REGION: ${ARK_CLOUD_REGION:-}
      ARK_CLOUD_BUCKET: ${ARK_CLOUD_BUCKET:-}
      ARK_CLOUD_PREFIX: ${ARK_CLOUD_PREFIX:-}
      ARK_CLOUD_ACCESS_KEY_ID: ${ARK_CLOUD_ACCESS_KEY_ID:-}
      ARK_CLOUD_SECRET_ACCESS_KEY: ${ARK_CLOUD_SECRET_ACCESS_KEY:-}
      ARK_CLOUD_LOCK_DAYS: ${ARK_CLOUD_LOCK_DAYS:-}
      ARK_TRUSTED_SIGNING_KEYS: ${ARK_TRUSTED_SIGNING_KEYS:-}
      ARK_LOG_LEVEL: ${ARK_LOG_LEVEL:-INFO}
      # Lets Ark warn while a finished restore request is still set (section 8).
      ARK_RESTORE_REQUEST: ${ARK_RESTORE_REQUEST:-}
      PGHOST: postgres
      PGPORT: 5432
      PGDATABASE: ${POSTGRES_DB:-myapp}
      PGUSER: ark_backup
      PGPASSWORD: ${ARK_DB_PASSWORD:?ARK_DB_PASSWORD is not set}
    volumes:
      - ark_backups:/backups
      - ark_state:/state
      # Only for a source of kind "dir": the app's files, read-only, below /sources.
      - files:/sources/local:ro
    networks: [internal, egress]
    depends_on:
      postgres:
        condition: service_healthy

  backend:
    environment:
      ARK_URL: http://ark:8080
    # ARK_TOKEN and ARK_DB_PASSWORD reach the backend through the app's env file.
    depends_on:
      ark:
        # Never service_healthy: an unconfigured Ark is unhealthy, and the
        # backend is what configures it.
        condition: service_started

volumes:
  ark_backups:
    # A fixed name, so a sync container in another compose project can mount it.
    name: ark-backups-myapp
  ark_state:
```

The `ark-restore` service that a restore needs is in section 8.

**Files and users.** Ark runs as UID and GID 1000. Its image creates `/backups` and `/state` owned by that user, and Docker gives an empty named volume the ownership of the image's folder on its first mount, so both volumes come up writable without anyone touching the server. Never mount them with `nocopy`. `ark_backups` holds the backups (section 9); on the host it is `/var/lib/docker/volumes/ark-backups-<app>/_data`, which the sync container mounts read-only (section 11). `ark_state` holds Ark's configuration, sources, run history, file index, lock and, when the operator created one, the key Ark signs its indexes with; losing it means sending the configuration again and re-hashing every source once (and creating and trusting a new signing key, if signed indexes were in use; section 9), nothing more.

**Fixed paths and hardening.** The image fixes `ARK_BACKUP_DIR` (`/backups`), `ARK_STATE_DIR` (`/state`), `ARK_SOURCES_ROOT` (`/sources`) and `ARK_PG_BIN` (the Postgres 18 binaries); an app mounts its volumes at these paths and never sets the variables. Ark writes only to `/backups`, `/state` (the restore test's dump and throwaway cluster go to `/state/tmp`), `/tmp` and, during a restore, the source folders and restore targets mounted into `ark-restore`, so both services run with a read-only root filesystem, a tmpfs on `/tmp`, no capabilities and `no-new-privileges` as shown. `PGPORT` defaults to `5432`; set it when the database listens elsewhere.

**Ark is required.** A production installation of an app runs with Ark. `ARK_URL` empty is for development only: no backup section in the tab, no role step, no pre-migration dump through Ark, no error, so the host dev loop works without the sidecar. An app that starts without Ark outside development refuses to migrate unless its skip variable for the pre-migration dump is set (section 6).

## 4 HTTP API

Base URL `http://ark:8080/v1`; `ARK_PORT` changes the port, 8080 by default, and a changed port must also go into the backend's `ARK_URL`. Every request except `GET /v1/health` sends `Authorization: Bearer <ARK_TOKEN>`; a missing or wrong token gets `401`. Bodies are JSON, times are UTC in ISO 8601 with `Z`. Every error, validation errors included, has one shape:

```json
{ "code": "source_unreachable", "message": "Source seaweed: access denied; check the key or SAS URL and its permissions.", "details": {} }
```

The app shows `message` to the user and may branch on `code`. The codes an app meets:

| Status | Code | Meaning and what the app does |
| --- | --- | --- |
| `401` | `unauthorized` | Missing or wrong token. Check that the backend and Ark read the same `ARK_TOKEN`. |
| `404` | `not_found` | No run or source with this id, or no such path. |
| `405` | `method_not_allowed` | The path exists, but not with this method. |
| `409` | `run_in_progress` | Another run holds the lock. Show it and offer to try again later. |
| `409` | `paused` | Backups are paused (section 4.6). Show until when. |
| `409` | `restore_pending` | A restore keeps the database closed (section 8). The app is not running in that state, so it meets this code only from a second tool. |
| `409` | `stale_generation` | The source list is older than the stored one (section 4.3). Read `GET /v1/sources`, then resend with a higher generation. |
| `413` | `body_too_large` | The request body is larger than 1 MiB. No valid request comes close. |
| `422` | `invalid_request` | The body is malformed; `details.errors` lists the fields. |
| `503` | `state_busy` | Another Ark process held the source list for more than 30 seconds, or the sources of an earlier `PUT /v1/sources` are still being checked (nothing was stored). Try again. |
| `500` | `dump_failed`, `database_unreachable`, `write_failed`, `encryption_failed`, `signing_failed`, `interrupted`, `verify_failed`, or another run error of section 4.5 | The pre-migration run failed; the run is in `details.run` (section 6). `write_failed` means the backup volume could not be written, for example because it is full. |
| `500` | `internal_error` | An unexpected error; Ark's log has the cause. The answer never carries a stack trace. |

Ark publishes its OpenAPI document at `GET /v1/openapi.json` and in the repository (`openapi/openapi.json`), so an app can generate types for its client.

### 4.1 Secrets

- Secret fields are write only. A response carries `<field>_configured: true` instead, one flag per secret field (for example `secret_access_key_configured`).
- Sources always carry their secrets in full, since the app holds them. There is no "keep the stored value" for sources.
- No response, log line, run record or error message ever contains a secret. Every error message and run issue passes the same redaction as the log, which replaces every known secret of four characters or more.

### 4.2 Health and status

`GET /v1/health` (no token, for the container healthcheck) answers `200 {"healthy": true}` or `503 {"healthy": false, "problems": ["backup_too_old"]}` with codes only.

`GET /v1/status`:

```json
{
  "api_version": 1,
  "ark_version": "1.0.0",
  "configured": true,
  "healthy": true,
  "problems": [],
  "running": null,
  "last_run": { "...": "a run, see 4.5" },
  "last_success": "2026-12-13T03:00:41Z",
  "last_restore_test": { "finished": "2026-12-13T03:04:10Z", "ok": true, "error": null },
  "last_restore": null,
  "paused": { "paused": false, "since": null, "until": null, "reason": null, "run_in_progress": false },
  "sources_generation": 7,
  "sources_confirmed": "2026-12-13T09:00:02Z",
  "next_run": "2026-12-14T03:00:00Z",
  "encryption": { "enabled": true, "recipient": "age1…" },
  "cloud": { "enabled": true, "endpoint": "https://…", "bucket": "…", "prefix": "myapp/", "lock_days": 30 }
}
```

`problems` is a list of `{code, severity, message}`; severity `error` makes Ark unhealthy, `warning` does not. The codes:

| Code | Severity | Meaning |
| --- | --- | --- |
| `not_configured` | error | No configuration received yet (Ark still dumps the database). |
| `no_sources` | error | No source list received yet. |
| `last_run_failed` | error | The newest run failed. |
| `backup_too_old` | error | The last successful scheduled run is older than 26 hours, or there is none yet. Runs the app starts itself do not count, so they cannot hide that the nightly backup no longer runs. |
| `restore_test_failed` | error | The newest restore test failed. |
| `restore_test_overdue` | error | The last passed restore test finished more than 8 days ago, or none has passed in the 8 days since the first scheduled run. |
| `postgres_unsupported` | error | The database is not Postgres 18. |
| `source_unreachable` | error | A source could not be read in the newest run. |
| `source_shrunk` | error | A source lists fewer than half of the most files it had in a kept backup, or none; see section 5.3. |
| `changed_file` | error | A file of a source declared immutable changed its content under the same path. |
| `file_changing` | warning | Files of a source changed during each of three reads in the newest run, so it holds neither their old nor their new content; the message names them. The rest of the source is backed up. Exclude files the app writes continuously, such as logs. |
| `corrupt_content` | error | Verify found a damaged content and moved it aside; the next run copies it again. |
| `verify_failed` | error | The newest verify found something other than damaged contents, such as an unreadable or unsigned index or a damaged dump; the message is the verify's first error. A later backup does not clear it, only a newer verify that passes. A verify that failed only because the newest backup was older than `--max-age` does not set it. |
| `contents_quarantined` | warning | `files/.corrupt` holds damaged contents that verify or a run moved aside; the message gives their number. They are removed `keep_days` after the move. |
| `index_unreadable` | error | The `index.json` of a backup cannot be read. Ark prunes nothing and hides nothing in the cloud tier until it is restored or the backup is removed by hand. |
| `sources_unconfirmed` | warning | The app has not confirmed its sources for 2 hours. |
| `cloud_failed` | error | The newest push to the cloud tier failed, or skipped a backup whose local objects are missing or do not match their index; the message names the backups. |
| `cloud_foreign` | warning | The cloud tier holds backups this installation neither keeps nor ever pushed, for example from a lost server; Ark never hides them (section 10). The message names them. |
| `cloud_index_unknown` | error | The `index.json` of a backup in the cloud tier holds a version Ark did not upload, which only someone with the cloud key can write. A restore from the cloud keeps using the version Ark recorded (section 10). |
| `disk_low` | warning | Less than 10 % or less than twice the newest dump's size is free in `/backups`, or `/state` has less space free than the restore test needs for the newest backup (its dump plus twice its database size). |
| `restore_needs_app_restart` | error | A restore finished and the database stays closed until the app's entrypoint opens it; restart the app. |
| `restore_incomplete` | error | A restore was interrupted or could not write every file; the database may be closed. Start it again with a new request. |
| `restore_request_left_set` | warning | The restore variables of a request that already ran are still set; remove them. |
| `backup_paused` | warning | The app paused the backups for a move of its files (section 4.6). |
| `state_damaged` | error | The restore journal in `/state` cannot be read; no restore runs until it is repaired. |

Healthy means: no problem of severity `error`.

`last_restore` is the newest one-shot restore (section 8), or `null`: `request`, `backup`, `files`, `state` (`started`, `loaded`, `swapped`, `files_failed`, `awaiting_app_start`, `completed` or `failed`), `started`, `updated`, `finished`, `error`, `pre_restore_backup` (the backup taken first), `kept_database` and `files_written`. `paused` is the pause of section 4.6, `{"paused": false, ...}` when there is none. While a restore keeps the database closed, `POST /v1/runs` for a backup or a pre-migration dump answers `409 restore_pending`.

### 4.3 Sources

`PUT /v1/sources` sends the full list of places the app's files live, with a generation number:

```json
{
  "generation": 7,
  "sources": [
    { "id": "db", "kind": "database" },
    { "id": "local", "kind": "dir", "path": "/sources/local", "immutable": true },
    {
      "id": "seaweed",
      "kind": "s3",
      "endpoint": "http://seaweedfs:8333",
      "bucket": "objects",
      "prefix": "",
      "exclude": ["backups/"],
      "region": "us-east-1",
      "path_style": true,
      "access_key_id": "ark-read",
      "secret_access_key": "…",
      "immutable": false
    }
  ]
}
```

- **Generation.** A number the app increments and stores with its storage settings whenever the list changes. Ark answers `409 stale_generation` to a lower generation, and to the same generation with a different list. The same generation with the same list is accepted and only confirms the sources (`sources_confirmed`). This makes concurrent senders (several workers, a restart during a change) safe: the newest list always wins.
- **Store, then check.** Ark stores every structurally valid list and answers `200` with each source's `reachable` and `error`. A source that cannot be reached is stored anyway and reported, so a move away from a broken provider still registers the new one. Only a malformed list gets `422`. A list holds at most 64 sources and at most one `database` source, an `exclude` list at most 256 entries, and a `path`, `prefix` or `exclude` entry must not contain control characters. The checks run four at a time and all of them within 45 seconds; a source whose check has not finished by then is answered with `reachable: null` and the `error` "Not checked: the checks of this list took longer than 45 seconds.", and the next run reads it as usual. Ark checks one list at a time: a `PUT /v1/sources` while the checks of another are still running gets `503 state_busy` and stores nothing, so the app sends it again a little later.
- **Errors of a source.** `error` in the check and `message` of a `source_unreachable` issue name the source and one fixed reason, never the provider's own answer, which can quote internal pages. For `s3` and `azure` sources the reasons are: access denied (key, SAS URL or permissions), the bucket or container does not exist, the TLS handshake or certificate check failed, no answer in time, the endpoint cannot be reached, the endpoint's host does not resolve, the endpoint is refused (see below), and "the read failed; see Ark's log" for anything else. The operator finds rclone's own line in Ark's log.
- `GET /v1/sources` returns the stored list without secrets: `generation`, `received` (when the list was stored), `confirmed` (when the same list was last confirmed), `accept_shrink` (the source ids whose next shrink is accepted), and per source `reachable`, `error` and `checked` (the time of the newest check).
- **After a restore.** A restore brings back the app's stored generation as it was in the backup, which may be lower than the one Ark holds. When the app gets `409 stale_generation` at its start, it reads `GET /v1/sources`, stores the stored generation plus one and sends its list again. The app's storage settings are what a restore brought back, so its list wins.

| Kind | Fields | Meaning |
| --- | --- | --- |
| `database` | none | The app keeps files in its database. The database is dumped in every run whatever the sources say; this kind only records that no copy is needed and lets a restore know. |
| `dir` | `path` (below `/sources/`), `exclude` | A folder mounted into Ark read-only. Ark skips `*.partial`, symbolic links and anything that is not a regular file inside it. A symbolic link anywhere in `path` itself, such as a source folder or one of its parents that is a link, is refused and the source is reported `source_unreachable`; mount the real folder instead. |
| `s3` | `endpoint`, `bucket`, `prefix`, `exclude`, `region`, `path_style`, `tls_verify`, `access_key_id`, `secret_access_key` | An S3 API bucket: SeaweedFS, MinIO, AWS, Hetzner and others. Use a read-only key. |
| `azure` | `account`, `container`, `prefix`, `exclude`, `sas_url` | An Azure Blob container through a read-only SAS URL (`sas_url`) whose permissions `sp` are read and list only (`r`, `l` or `rl`). Account keys and broader SAS URLs are refused, since Ark never writes to a source. |

Every source also has `id` (stable, `[a-z0-9-]`, at most 32 characters) and `immutable` (section 5.1). `exclude` lists path prefixes that are never copied, such as old backups the app keeps inside its own store.

**Endpoint rules.** Ark checks the host of an `s3` endpoint or an `azure` SAS URL when the app reports the source and when a run lists it. A host that resolves to a loopback, link-local or unspecified address (`localhost`, `127.0.0.1`, `::1`, `169.254.169.254`, `0.0.0.0`) is refused. `tls_verify: false` is allowed only for a host whose addresses are all private, such as `http://seaweedfs:8333` on the Docker network; a host with a public address must pass the certificate check. A refused source is stored as usual and reported `source_unreachable` with the reason. rclone resolves the host again itself and follows HTTP redirects, so the check keeps honest mistakes and simple attacks away from Ark's own container and a cloud metadata service; it is not a network policy.

`POST /v1/sources/{id}/accept-shrink` confirms that a listed source lost files on purpose (a large clean-up in the app), so the next run accepts the new size (section 5.3). An id the list does not name is `404 not_found`.

### 4.4 Configuration

`GET /v1/config` and `PUT /v1/config`; a `PUT` replaces the whole document:

```json
{
  "schedule": { "hour_utc": 3 },
  "retention": { "keep_days": 14, "keep_min": 7, "pre_migration_revisions": 5 },
  "restore_test": { "weekday": 7 }
}
```

| Field | Range | Default |
| --- | --- | --- |
| `schedule.hour_utc` | 0 to 23 | 3 |
| `retention.keep_days` | 3 to 3650 | 14 |
| `retention.keep_min` | 3 to 365; the newest this many successful backups are kept whatever their age | 7 |
| `retention.pre_migration_revisions` | 1 to 100; the newest pre-migration dump of each of this many revisions is kept | 5 |
| `restore_test.weekday` | 1 (Monday) to 7 (Sunday); the scheduled run of that day includes the restore test | 7 |

An unconfigured Ark uses the defaults and reports `not_configured` until the app has sent a configuration once. The encryption recipient and the cloud tier are not part of this document; `GET /v1/status` shows them read only.

The run of a day's slot is due once `hour_utc` has passed. A slot missed while Ark was down runs once, two minutes after Ark starts, so the app can send its configuration and sources first. Only a successful scheduled run counts as the slot's run, and on the restore test day only one that included the restore test. A manual run or restore test the app starts does not replace it, so the nightly backup and the weekly restore test keep running however many runs the app starts; while such a run is going, the scheduled one waits for it to finish. A run left marked running by a command that was killed is marked `interrupted` at the next check, so it does not hold the slot.

`POST /v1/cloud/test` checks the cloud tier from Ark's env (section 10) and answers `{"ok": true}` or `{"ok": false, "code": "...", "message": "..."}`, for a test button. The code is `cloud_off` when Ark's env configures no cloud tier and `cloud_failed` when the check fails.

### 4.5 Runs and backups

A run:

```json
{
  "id": "2026-12-13T03-00-00Z",
  "trigger": "scheduled",
  "state": "succeeded",
  "phase": null,
  "started": "2026-12-13T03:00:00Z",
  "finished": "2026-12-13T03:04:10Z",
  "error": null,
  "postgres_version": "18.1",
  "dump_bytes": 18234112,
  "files_total": 412,
  "files_new": 3,
  "restore_test": "passed",
  "cloud": "pushed",
  "revision": null,
  "issues": [],
  "progress": null
}
```

- `trigger`: `scheduled`, `manual`, `pre-migration`, `restore-test`, `verify`, and `pre-restore` for the backup a restore takes first (section 8).
- `state`: `queued`, `running`, `succeeded`, `failed`. While running, `phase` is one of `dumping`, `copying`, `encrypting`, `restore-test`, `cloud`, `pruning`, `verifying`.
- `restore_test`: `passed`, `failed` or `skipped`; `cloud`: `pushed`, `failed` or `off`.
- `error` is `null` or `{"code": "...", "message": "..."}`. Besides the problem codes, a run can fail with `dump_failed` (also when `pg_dump` waits more than 10 minutes for a lock or sends no data for 30 minutes), `write_failed` (the backup volume cannot be written, or a content already in it cannot be read), `encryption_failed`, `signing_failed` (the operator created a signing key in `/state`, but it cannot be read), `database_unreachable`, `postgres_unsupported`, `content_missing` (a content the run copied vanished from the store before the index was written), `state_key` (the stored source credentials cannot be decrypted with `ARK_SECRET_KEY` or `ARK_SECRET_KEY_PREVIOUS`), `age_missing` (the age tool is missing from the image), `unsafe_path` (a path in the backup folder leads outside it through a symbolic link), `state_busy` (another process held the source list for more than 30 seconds while the run read it or recorded its file counts), `interrupted` and `internal_error` (an unexpected error; Ark's log has the cause). A verify run fails with `corrupt_content` when it found only missing or damaged contents, `backup_too_old` when only the newest backup was older than `--max-age`, and `verify_failed` otherwise. A failure inside one source, such as `content_names_exhausted` when every name for a content is taken, is reported on that source as `source_unreachable` and does not fail the run. `issues` lists what the run found as `{code, message, source}`, with the codes of the problem table (`source_unreachable`, `changed_file`, `cloud_failed` and others); `revision` is set for pre-migration runs.
- The id is the run's start time; a backup created by a run has the same id.
- `progress` is `null`, or while the run copies or dumps `{"source", "files_done", "files_total", "bytes_done", "bytes_total", "estimate", "updated"}`. Copying counts the files of one source against its listing, so both totals are exact. A dump counts the bytes written against the previous dump's size, with `estimate: true` and no total for the first dump. It is refreshed every two seconds; poll `GET /v1/runs/{id}` or the `running` run in `GET /v1/status` at that pace for a progress bar.

| Request | Answer |
| --- | --- |
| `POST /v1/runs` `{"trigger": "manual"}` | `202` with the run, `409 run_in_progress` while another run holds the lock. |
| `POST /v1/runs` `{"trigger": "restore-test"}` | `202`; runs a backup that includes the restore test, to clear `restore_test_failed` without waiting a week. Ark holds no age identity, so it tests a fresh dump before encryption rather than an archive. |
| `POST /v1/runs` `{"trigger": "verify"}` | `202`; re-hashes every kept content (section 9). |
| `POST /v1/runs` `{"trigger": "pre-migration", "revision": "0007_assets"}` | Waits for the lock up to 10 minutes, then dumps; answers `200` with the finished run, `409 run_in_progress` when the lock stayed taken, or `500` with the run's error code and the run in `details.run`. See section 6. |
| `GET /v1/runs?limit=20` | The newest runs, newest first. |
| `GET /v1/runs/{id}` | One run, for polling. |
| `GET /v1/backups` | Every kept backup: `id`, `trigger`, `created`, `revision` (pre-migration only), `postgres_version`, `dump_bytes`, `encrypted`, `files`, `restore_tested`, `verified`, `in_cloud`. |

There is deliberately no endpoint to download or restore a backup. An archive holds password hashes and secrets, and a restore must not be started by the app it replaces.

### 4.6 Pause

| Request | Answer |
| --- | --- |
| `PUT /v1/pause` `{"minutes": 60, "reason": "moving files to SeaweedFS"}` | `200` with the pause. Starts a pause, or renews the one in force for that many minutes from now, 1 to 360. `reason` has 1 to 200 characters without control or format characters such as line breaks or bidi controls. |
| `GET /v1/pause` | `{"paused", "since", "until", "reason", "run_in_progress"}`. |
| `DELETE /v1/pause` | `200`; backups resume at once, and a nightly run missed during the pause starts within a minute. |

While paused, `POST /v1/runs` for a backup answers `409 paused`, the schedule starts nothing, and the status carries the warning `backup_paused`. Pre-migration dumps and verify still run, because they do not read the sources. A one-shot restore that takes a backup of the current state first is refused with `paused` before it changes anything (section 8). A run that started before the pause goes on to the end; `run_in_progress` stays `true` until it has finished. A pause that is not renewed expires, so a crashed app cannot stop the backups for good; once backups stay off long enough, `backup_too_old` raises the alarm as usual. `since` is when the pause in force started; a renewal keeps it and sets a new `until`, and a pause started after the previous one ended or expired starts afresh. Only scheduled runs count for `backup_too_old`, so runs the app starts itself during a long pause do not hide that the nightly backup stopped.

## 5 Sources and the live switch of the data host

Every app may move its files between providers while it runs (from the database to a folder, from a folder to SeaweedFS, and so on). Ark does not take part in the move, but the app keeps Ark's view correct throughout.

### 5.1 Rules for every app

1. **Send the full list on every start**, from the entrypoint after migrations (section 6), and again **every hour** from any process. The generation makes duplicates harmless.
2. **Send it in the same flow that commits a change**, right after the commit. A failed send is shown to the user as a warning; the hourly send repairs it.
3. **Pause the backups during a move** (section 5.2), so no run sees it half done.
4. **Give sources stable ids.** The id appears in the manifest and tells a restore where a file belongs. Reusing an id for a different place is a bug.
5. **Declare `immutable` honestly.** `true`: a path is written once and never changes (uploads stored under a random id); a changed file raises `changed_file`, which points to damage or tampering. `false`: paths may be overwritten (a logo stored under a fixed name); the new content is simply stored as well. Nothing is lost either way, because every content stays as long as a kept manifest names it.
6. **Write files by rename.** An app writes a new file under a temporary name ending in `.partial` and renames it into place, so Ark never reads half a file. Ark also re-checks size and modification time after hashing and retries a file that changed, but a rename is the guarantee.
7. **Give Ark read-only access.** Mount folders `:ro`; create a separate read-only key or SAS for a bucket and keep it with the app's storage settings, for Ark only.

### 5.2 A move, step by step

1. The app pauses the backups, `PUT /v1/pause` with a duration that covers the copy, and waits until `GET /v1/pause` answers `run_in_progress: false`. When `ARK_URL` is set and the pause fails, the move does not start.
2. It copies its files to the new place (its own job), renewing the pause while the copy runs.
3. It switches its own reads and writes to the new place, commits, and sends the new source list with a new generation.
4. It deletes or keeps the old copies, as its own rules say.
5. It ends the pause, `DELETE /v1/pause`. On any failure on the way it ends the pause too, after switching back; a pause it cannot end expires on its own.

No backup runs between steps 1 and 5, so every run sees the sources either before the move or after it. The old copy stays in place until the switch, which covers the time without backups.

### 5.3 The shrink guard

A wrong mount, a wrong prefix or an emptied bucket would otherwise look like a source that simply has no files, and every run would succeed. So a run fails with `source_shrunk` when a source that held files lists none, or fewer than half of the most files it listed in any successful run whose backup is still kept. Comparing with the kept maximum rather than the last run catches a source that loses a little every night once the losses add up, before retention prunes the copies. The app's tab offers to confirm a deliberate clean-up (`accept-shrink`); the next run then accepts the new size and the comparison starts again from it.

Removing a source from the list is not a shrink: Ark forgets the counts of a source the list no longer names, and a source added back starts a fresh comparison. A listed source that cannot be read in one run keeps its counts. `accept-shrink` stays a call the app makes on its own: it is a deliberate user action in the settings tab, and the copies of the missing files stay in every kept backup and in the NAS snapshots.

## 6 Entrypoint duties: the database role, sources and the pre-migration dump

When `ARK_URL` is set, the app's entrypoint does this on every start, in this order. When it is empty outside development, the entrypoint refuses to migrate a database with pending migrations, because there is no pre-migration dump, unless `<APP>_SKIP_PRE_MIGRATION_DUMP=true` is set.

0. **Open the database after a restore.** When `GET /v1/status` shows `last_restore.state` `awaiting_app_start`, connect to the `postgres` database as the owner and run `ALTER DATABASE <db> WITH ALLOW_CONNECTIONS true`. Open it only in this state: Ark keeps it closed after a failed file restore on purpose. Ark notices the open database and marks the restore completed. When Ark cannot be reached and the database refuses connections, the entrypoint stops with a log line that says a restore may be waiting and Ark must be started first; it never opens the database on a guess.
1. **Ensure the role.** Create `ark_backup` if it is missing, set its password, grant it `pg_read_all_data`, all idempotent. Pass the password as a SCRAM verifier computed in the app, so the plaintext never reaches the Postgres log. A migration cannot do this: the role must exist before the first pre-migration dump, and roles are not part of a dump, so a restore into a fresh cluster needs it recreated.
2. **Pre-migration dump.** Compare the database revision with the migration heads. When a migration is pending and the database has tables, `POST /v1/runs` with `{"trigger": "pre-migration", "revision": "<current revision>"}` and a timeout of at least 15 minutes (Ark waits up to 10 for a running backup, then dumps, so a nightly run that is copying many files delays the start). On any error, or when Ark is unreachable for 60 seconds, refuse to start, unless `<APP>_SKIP_PRE_MIGRATION_DUMP=true` is set; that variable applies on every start while it is set. The revision is matched against `[A-Za-z0-9_.-]{1,64}`.
3. **Migrate.**
4. **Send the sources** (section 5.1), with the stored generation. A failure is logged, not fatal; the hourly send repairs it.

Ark keeps, for each of the newest `retention.pre_migration_revisions` revisions, the newest pre-migration dump. A migration that fails on every start therefore cannot push out the dumps of earlier revisions.

## 7 The settings tab

Each app gets one **Storage and backup** tab in its settings, for users with the app's settings permission (which should require two-factor authentication). It has two parts with different owners:

**Storage, owned by the app.** The provider, its settings, the live switch with its progress, and the read-only credentials for Ark. The app works without Ark; nothing here depends on it.

**Backup, through Ark.** Shown only when `ARK_URL` is set.

- State: healthy or the `problems` with their messages, last run, last success, next run, last restore test, when the sources were last confirmed.
- Back up now, run a restore test now, verify now (`POST /v1/runs`), with a progress bar from the run's `progress` by polling `GET /v1/runs/{id}` every two seconds.
- Schedule, retention and the restore test day (`PUT /v1/config`).
- Read only: the encryption recipient and the cloud destination from `GET /v1/status`, with the test button (`POST /v1/cloud/test`), and a note that they are changed in Ark's env file on the server.
- `source_shrunk`: the affected source with a button to confirm a deliberate clean-up.
- The list of backups (`GET /v1/backups`), read only.
- The last restore from `last_restore`, with its state and error.
- How to restore: the stack variables of section 8 for this app, with the chosen backup's id filled in and the current UTC time as `ARK_RESTORE_REQUEST`, each with a copy button.

Never show secrets; show "configured". Never offer a download or restore button. The app **must** alert through its own mail when a problem of severity `error` appears or persists for more than a day; Ark itself sends no mail.

## 8 Restore

A restore is a one-shot service in the app's stack, started by stack variables, so it works from Portainer's stack editor as well as from a shell. Ark never restores on the app's request (the app has no restore button), and the variables say twice which backup to restore.

```yaml
  ark-restore:
    image: ghcr.io/deloarts/ark:<version>   # the same version as the ark service
    profiles: [ark-restore]
    restart: "no"
    command: ["restore-request"]
    # A one-shot job: the image's healthcheck asks the API, which this service does not run.
    healthcheck:
      disable: true
    read_only: true
    tmpfs: [/tmp]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    environment:
      # Everything the ark service has (section 3), for the backup taken before the restore:
      ARK_APP: myapp
      ARK_SECRET_KEY: ${ARK_SECRET_KEY:?ARK_SECRET_KEY is not set}
      ARK_SECRET_KEY_PREVIOUS: ${ARK_SECRET_KEY_PREVIOUS:-}
      ARK_AGE_RECIPIENT: ${ARK_AGE_RECIPIENT:-}
      ARK_TRUSTED_SIGNING_KEYS: ${ARK_TRUSTED_SIGNING_KEYS:-}
      ARK_LOG_LEVEL: ${ARK_LOG_LEVEL:-INFO}
      PGHOST: postgres
      PGPORT: 5432
      PGDATABASE: ${POSTGRES_DB:-myapp}
      PGUSER: ark_backup
      PGPASSWORD: ${ARK_DB_PASSWORD:?ARK_DB_PASSWORD is not set}
      # The request, set only while a restore is wanted:
      ARK_RESTORE_BACKUP: ${ARK_RESTORE_BACKUP:-}
      ARK_RESTORE_CONFIRM: ${ARK_RESTORE_CONFIRM:-}
      ARK_RESTORE_REQUEST: ${ARK_RESTORE_REQUEST:-}
      ARK_RESTORE_FILES: ${ARK_RESTORE_FILES:-}
      ARK_RESTORE_SAFETY_BACKUP: ${ARK_RESTORE_SAFETY_BACKUP:-}
      ARK_RESTORE_FROM: ${ARK_RESTORE_FROM:-}
      ARK_RESTORE_CLOUD_INDEX_SHA256: ${ARK_RESTORE_CLOUD_INDEX_SHA256:-}
      # For an "s3" source with id "media", where and how it is written back:
      # ARK_RESTORE_SOURCE_MEDIA_ENDPOINT: ${ARK_RESTORE_SOURCE_MEDIA_ENDPOINT:-}
      # ARK_RESTORE_SOURCE_MEDIA_BUCKET: ${ARK_RESTORE_SOURCE_MEDIA_BUCKET:-}
      # ARK_RESTORE_SOURCE_MEDIA_ACCESS_KEY_ID: ${ARK_RESTORE_SOURCE_MEDIA_ACCESS_KEY_ID:-}
      # ARK_RESTORE_SOURCE_MEDIA_SECRET_ACCESS_KEY: ${ARK_RESTORE_SOURCE_MEDIA_SECRET_ACCESS_KEY:-}
      RESTORE_PGUSER: ${POSTGRES_USER:?POSTGRES_USER is not set}
      RESTORE_PGPASSWORD: ${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}
      RESTORE_AGE_IDENTITY: ${RESTORE_AGE_IDENTITY:-}
    volumes:
      - ark_backups:/backups
      - ark_state:/state
      # A "dir" source read-write, at the same path as in the ark service:
      - files:/sources/local
    networks: [internal, egress]
    depends_on:
      postgres:
        condition: service_healthy
```

`RESTORE_PGUSER` and `RESTORE_PGPASSWORD` name the database owner, usually the app's own owner keys, because Ark's role only reads. An app with an `s3` or `azure` source adds that source's destination and write keys from the table below; Ark never writes with the read-only credentials it stores. The destination host passes the same endpoint check as a source ([section 4.3](#43-sources)): a host that resolves to a loopback, link-local or unspecified address is refused, and `tls_verify: false` needs a host with only private addresses. A destination that fails the check stops the restore with `target_unusable` before anything changes.

**The request.**

| Variable | Meaning |
| --- | --- |
| `ARK_RESTORE_BACKUP` | The backup id, as the app's tab lists it. |
| `ARK_RESTORE_CONFIRM` | The same id typed a second time; the two must match. |
| `ARK_RESTORE_REQUEST` | The current UTC time, such as `2026-12-12T09:30Z`. It identifies the request, which runs once. A time more than an hour old or five minutes ahead is refused. |
| `ARK_RESTORE_FILES` | `all` (default): every file of the backup back to its path, newer files with other names stay. `missing`: only files that are absent now. `none`: the database only. |
| `ARK_RESTORE_TARGET_<SOURCE>` | `skip` to leave a source alone, or an absolute folder in the `ark-restore` container to write its files there instead. The folder must be a volume mounted into `ark-restore`, since its root filesystem is read-only. |
| `ARK_RESTORE_SOURCE_<SOURCE>_ENDPOINT`, `..._BUCKET`, `..._ACCESS_KEY_ID`, `..._SECRET_ACCESS_KEY` | Where an `s3` source is written back and the write keys for it, all required. `..._REGION` is optional (`us-east-1` by default). The endpoint, bucket and region come only from these variables, never from the backup, so an app cannot send the write keys to another host or pick the bucket they write; the restore prints the endpoint and bucket the backup read beside them for comparison. |
| `ARK_RESTORE_SOURCE_<SOURCE>_CONTAINER`, `..._SAS_URL` | The container and a writable https SAS URL for an `azure` source, both required and taken only from these variables. |
| `ARK_RESTORE_SAFETY_BACKUP` | `run` (default) or `skip`: whether a backup of the current state is taken first. |
| `ARK_RESTORE_ALLOW_INCOMPLETE` | `yes` to restore the files of a backup that could not read every source. |
| `RESTORE_AGE_IDENTITY` | The age identity's content, for an encrypted backup. |
| `ARK_RESTORE_FROM` | `local` (default) or `cloud`: read the backup from the cloud tier instead of `/backups`, for when the local backups are lost. The service then needs the `ARK_CLOUD_*` keys of the ark service and `RESTORE_AGE_IDENTITY`, since every cloud backup is encrypted. |
| `ARK_RESTORE_CLOUD_INDEX_SHA256` | With `ARK_RESTORE_FROM=cloud`: the SHA-256 of the backup's `index.json` to restore from, to restore another version than the one Ark would choose, which is the version recorded in `/state`, the newest one a trusted key signed or else the oldest one (section 10). |
| `ARK_TRUSTED_SIGNING_KEYS` | Optional, only with signed indexes (section 9): the public signing keys, separated by commas, whose signature an index must carry. When set, a backup whose index no listed key signed is refused with `index_unsigned` before anything changes. |

`<SOURCE>` is the source id in capitals with dashes as underscores: `pdm-files` becomes `PDM_FILES`. A pre-migration backup holds the database only, so no files are restored from it.

**What the service does.** It exits 0 when nothing is requested or the request already ran, and 1 on any failure, so the container's state in the stack tells the outcome and its log tells why.

1. Waits up to 15 minutes for a running backup, holding the run lock from then on.
2. Refuses a backup whose index no trusted key signed, when `ARK_TRUSTED_SIGNING_KEYS` is set, before anything else. Then finishes what an interrupted restore left: reopens a database it closed, drops a half-loaded `<db>_restore`. A request that ran before is not run again.
3. Checks everything before changing anything: the backup exists and is complete, its index carries a signature by a trusted key when `ARK_TRUSTED_SIGNING_KEYS` is set, its dump and every content it restores are intact, every file it restores has a path inside its source, the dump and every encrypted content it restores can be decrypted with `RESTORE_AGE_IDENTITY` (`identity_required` without it, `decryption_failed` with a wrong one), the owner may create databases and owns `<db>`, every target is writable. Any failure ends here, with nothing changed.
4. Takes a backup of the current state, kept like any other backup, unless the request skips it. While the app pauses the backups (section 4.6), this backup cannot run, so the restore stops at step 3 with `paused`: wait until the pause ends, or set `ARK_RESTORE_SAFETY_BACKUP=skip`.
5. Restores the dump into `<db>_restore` while the app keeps running, checks the row counts against the backup's index and analyzes it.
6. Closes `<db>`, ends its sessions, and in one transaction renames it to `<db>_before_restore_<time>` and `<db>_restore` to `<db>`. Whatever the app wrote since the backup is no longer in `<db>`, and stays readable in the kept database. Only the newest kept database of this app stays; a later restore drops older ones. When a second restore follows before the app opened the first one, the database from before the first stays kept. The restored database takes over the owner, encoding, locale, database settings and privileges of the one it replaces. Sessions of other roles, a superuser's above all, can only be ended when `RESTORE_PGUSER` is a superuser; otherwise the swap fails and `<db>` opens again.
7. Writes the files with the database closed, each to a temporary name, checked against its SHA-256 and renamed into place. Symbolic links in the target are never followed, from `/sources` down. The manifest's sources are checked again with the rules `PUT /v1/sources` applies before anything is written, so a damaged or crafted backup cannot name a folder outside `/sources`. When a write fails, the database stays closed and the service exits 1; a new request for the same backup writes the files only.
8. Leaves the restored `<db>` closed and logs "restart the app's backend now". The app's entrypoint opens it on its next start (section 6), so the app cannot keep running on what it cached from the old data. Until then Ark holds back every backup and reports `restore_needs_app_restart`.

Nothing outside the database is restored: roles, Redis and the app's caches stay as they are, and the entrypoint recreates `ark_backup` on its next start (section 6).

**Step by step, in Portainer or with compose.**

1. In the app's tab, note the id of the backup to restore.
2. Set `ARK_RESTORE_BACKUP`, `ARK_RESTORE_CONFIRM`, `ARK_RESTORE_REQUEST` (and `RESTORE_AGE_IDENTITY` for an encrypted backup), add `ark-restore` to `COMPOSE_PROFILES`, and update the stack. With compose: `docker compose --profile ark-restore up -d` after editing the env file.
3. Follow the log of `<app>-ark-restore-1`. It ends with "restore finished" and exit code 0, or with the reason it stopped.
4. Restart the backend container.
5. Remove the restore variables and the profile and update the stack. Until then Ark reports `restore_request_left_set`.

The app keeps running until the swap in step 6 and fails its requests from then until it is restarted. Stopping the backend before the restore is not needed and does not help: updating the stack starts it again.

**The command line.** Where a shell exists, `ark restore` does the same interactively: it refuses while other sessions use the database, prints the plan, asks for confirmation (`--yes` for scripts), swaps the databases the same way and opens both. Files go to `--files-to <dir>/<source id>/` or to `--files-target <source id>=<target>`, a folder or an rclone remote configured by `RCLONE_CONFIG_<NAME>_*` variables; `--no-database` restores the files only, `--root <dir>` reads from a copy of the backup folder, `--from-cloud` reads from the cloud tier (with `--index-sha256 <hash>` to pin the index version, section 10), and `--identity <file>` may be given several times after a rotation. `ark restore-test [<backup id>]` restores a backup into a throwaway cluster without touching the database.

**After a lost server**, copy the app's backup folder back into the `ark-backups-<app>` volume from the NAS first (rsync or scp, done by someone with access to the server's disk); the sync never runs the other way. Where nobody has, restore from the cloud tier with `ark restore --from-cloud`. The restored instance needs the same app secrets as the dumped one, such as the keys it uses to sign sessions and encrypt stored secrets.

Never point the `ark` service at a restore by changing its command: its restart policy would run it again every time it exits.

## 9 Backup folder layout

`/backups`, the `ark_backups` volume (`ark-backups-<app>` on the host):

| Path | Content |
| --- | --- |
| `runs/<run id>/dump.pgdump[.age]` | The database dump of a scheduled or manual run. |
| `runs/<run id>/manifest.json[.age]` | Source definitions (no secrets) and every file: source id, path, size, SHA-256. |
| `runs/<run id>/index.json` | Plaintext: run id, trigger, Postgres version, row counts per table, the SHA-256 of every content the manifest names together with the SHA-256 of its stored form and, for an encrypted content, the age recipient it was encrypted to, the SHA-256 of the stored dump and manifest, the age recipient used. No paths. |
| `runs/<run id>/index.json.sig` | The index's Ed25519 signature: one line `ark-signature-v1 <public key> <signature>`, the signature taken over the exact bytes of `index.json`. |
| `pre-migration/<run id>_<revision>/dump.pgdump[.age]`, `index.json` and `index.json.sig` | Pre-migration dumps. |
| `files/<2 hex>/<sha256>[.age]` | Each content once, named by the SHA-256 of its plaintext. Never overwritten. |
| `files/<2 hex>/<sha256>.<n>.age` | An encrypted copy of a content that replaced a damaged or missing one an older backup still names, or one encrypted to an earlier recipient. Encrypted output differs on every write, so the copy gets its own name and every index names only files with the stored hash it recorded. |
| `files/.corrupt/` | Contents verify found damaged, kept for inspection and removed `keep_days` after they were moved there. |

- A run directory is complete when its `index.json` exists; the index is written last, right after its signature, so a complete backup always holds both. Every file appears under its final name only when complete (`*.partial` before), and encrypted files are encrypted while they are written, so no plaintext ever lands under a final name.
- **Signed indexes, optional.** The history is protected first by the NAS snapshots and the cloud tier's object lock. As an extra hardening, the operator runs `ark signing-key` once, which creates an Ed25519 signing key in `/state` and prints its public key (`ark-ed25519:` and 43 characters); from then on Ark signs every index it writes as `index.json.sig`, and the index names the hash of every other file, so its signature covers the whole backup. Without a key no signature is written and nothing fails; a key file that is present but unusable fails every run with `signing_failed`. Verify and restore take `ARK_TRUSTED_SIGNING_KEYS` (and `--trusted-key` on the command line): when it is set, an index without a valid signature by a listed key is an error for verify and refused by restore (`index_unsigned`), and verify does not check or move the contents such an index names. While it is unset, unsigned indexes are the normal state and verify passes them without a line each, and it reports a signature that does not match its own index as an error without checking or moving the contents that index names. Indexes written before the key existed stay unsigned until they are pruned.
- Every name in an index is checked when it is read: a content name is `<2 hex>/<sha256>` with an optional `.age` or `.<n>.age`, and a run directory holds only `dump.pgdump`, `manifest.json` (each with an optional `.age`), `index.json` and `index.json.sig`. An index naming anything else counts as unreadable. Verify moves a damaged content aside only when no index it checked recorded the stored hash the file has.
- A backup reuses a held content only in the form it writes itself: plaintext while `ARK_AGE_RECIPIENT` is unset, encrypted to the current recipient while it is set. After the recipient changes or is removed, the next run copies every content again, under a numbered name or as plaintext, so a backup never needs an identity its dump does not. A content in an index from before Ark recorded the recipient counts as encrypted to that index's recipient.
- Pruning and verify work from the indexes alone, so they need neither the age identity nor `/state`. The index reveals file counts, sizes and which known contents are present (a content's name is its plaintext hash), not paths or content; acceptable for these apps, whose paths are random ids.
- Retention: a backup is pruned when it is older than `keep_days` measured from the newest successful backup (not from the clock), and only if more than `keep_min` successful backups remain. Pruning also runs after a failed run, under the same floor, so a full disk can recover and the last good backups always stay. A run that fails before it writes its index removes no contents, so the next run does not copy them again. While any `index.json` cannot be read, nothing is pruned and nothing is hidden in the cloud tier (`index_unreadable`), because the contents only that backup names would look unneeded.
- Ark never writes outside `/backups`, `/state` and `/tmp` (and, during a restore, the folders it restores into), and ignores `.sync/` (Resilio) and temporary files of sync tools.

## 10 The cloud tier

Optional, configured in Ark's env only:

| Variable | Meaning |
| --- | --- |
| `ARK_CLOUD_ENDPOINT`, `ARK_CLOUD_REGION`, `ARK_CLOUD_BUCKET`, `ARK_CLOUD_PREFIX` | Where. The region defaults to `us-east-1`, the prefix to `<ARK_APP>/`. |
| `ARK_CLOUD_ACCESS_KEY_ID`, `ARK_CLOUD_SECRET_ACCESS_KEY` | The key, with the rights below. |
| `ARK_CLOUD_LOCK_DAYS` | The object lock retention Ark sets, at least the bucket's default; 30 when unset. |

- The cloud tier requires `ARK_AGE_RECIPIENT`; Ark refuses to start with a cloud tier and no recipient.
- **The bucket** has versioning and object lock enabled and a lifecycle rule that removes noncurrent versions after the lock period.
- **The key** may put, get and list objects and their versions, and set object retention. It may create delete markers (a plain `DeleteObject`) but must not delete versions (`DeleteObjectVersion`) or bypass governance retention. Ark checks the bucket's versioning and lock at start and on `POST /v1/cloud/test`.
- Ark locks every object it uploads or extends in compliance mode, whatever the bucket's default rule says, so no permission can remove a lock before it expires.
- **Keys and backup names.** A backup is named by its folder name everywhere, in the API's cloud flag, in `restore --from-cloud --list`, in `verify --cloud` and in the record in `/state`: `<run id>` for a run and `<run id>_<revision>` for a pre-migration dump. Its objects lie under `runs/<run id>/` or `pre-migration/<run id>_<revision>/` below the prefix, the contents under `files/`. Ark trusts, restores and hides only keys of exactly that shape with the file names of a run directory; any other key is left alone.
- **A backup goes up as a unit.** Before uploading, Ark checks every object of a backup against its index: it exists, has the recorded size and, when it is not in the bucket yet, the recorded SHA-256, which it also sends as the upload's S3 checksum so the bucket refuses changed bytes. An object counts as already in the bucket when its current version is the one Ark recorded in `/state` after uploading or checking it, or, without a record, when S3's SHA-256 checksum of that version equals the stored hash; metadata alone never counts. A backup that fails the check uploads nothing and the run reports `cloud_failed` naming it; the other backups are still pushed, and the objects of the skipped one already in the bucket keep their retention and are never hidden. Within a backup the contents go first, then the dump, the manifest and `index.json.sig`, and the index last, so an index in the bucket never names an object that is missing and always has its signature.
- **Every run extends the retention** of every object a kept backup still needs, so a content uploaded once years ago stays locked as long as it is in use. Ark records the retention it set, so only an object whose lock runs short is touched. Pruning creates delete markers; the lifecycle rule removes the versions only after their lock expired.
- **Ark hides only its own backups.** A backup in the bucket that this installation neither keeps nor ever pushed, such as one from a lost server, is foreign: the run reports the warning `cloud_foreign` naming it and never hides it or the contents its current index names. A push never hides more than half of the backups in the bucket at once. When hiding fails after the uploads, the run reports `cloud_failed` and still records what went up.
- **Index versions are recorded.** Ark records the version id and SHA-256 of every `index.json` it uploads in `/state`. When the key of an index holds another version with a different content, the run reports `cloud_index_unknown` and uploads its own index again on top.
- **How a cloud restore picks the index version.** It takes the version the operator pinned (`ARK_RESTORE_CLOUD_INDEX_SHA256` for `ark-restore`, `--index-sha256` for `ark restore --from-cloud`), else the version recorded in `/state`, else, with `ARK_TRUSTED_SIGNING_KEYS` set, the newest version a trusted key signed, and otherwise the oldest version of the backup's `index.json`. Under object lock the first write of an existing backup's index is the one Ark uploaded, and someone with the cloud key can only add newer versions. When the choice falls to the oldest version and the key holds versions with different contents, the restore logs a warning that lists every version with its id, upload time and SHA-256, so the operator can pin another; `ark restore --from-cloud --list` marks every backup whose index has more than one version. With trusted keys every choice must carry a trusted signature (any version of `index.json.sig` may hold it), and a backup without one is refused with `index_unsigned`. Every other object is then read newest version first, checked against that index, with a fallback to older versions, so an object overwritten by an attacker with the key is still recoverable. `ark verify --cloud` picks the index versions the same way, without a pin. An index version larger than 256 MiB is never read. Every downloaded file is written below the restore folder.
- **The index in the bucket is plaintext.** `index.json` is not encrypted: it shows the database name, the row count of every table, the number and sizes of the contents and the hashes of their plaintext. The dump, the manifest and every content are age-encrypted.
- **What it protects against:** someone who takes over the server and its keys can stop new backups and hide old ones behind delete markers, but cannot destroy a locked version for `ARK_CLOUD_LOCK_DAYS`. Detection must therefore be faster than the lock period (section 11).

## 11 Off-site copy and monitoring

- **Resilio Sync** shares each app's `ark-backups-<app>` volume one way, server to NAS, with a read-only key and `*.partial` in its ignore list. The NAS takes scheduled Btrfs snapshots of the received folder, which nothing on the server can reach.
- **Verify on the NAS** runs the same image (`ark verify --root /path/to/copy --max-age 26h`) on a schedule, with a notification on failure. It checks every complete run against its index, fails on an `index.json` it cannot read, treats a newer run whose files are still arriving as in transit for 6 hours, and fails when the newest complete backup is older than `--max-age`. It needs neither `/state` nor the age identity. Give it `ARK_TRUSTED_SIGNING_KEYS` with Ark's public signing keys, so it also fails on an index someone rewrote in the backup folder, the Resilio peer or the copy. **This task is required**: it is the alert that still works when the server is gone. With `--root` verify only reports; it never moves anything in the copy. On the server, `POST /v1/runs {"trigger": "verify"}` and `ark verify` move damaged contents to `files/.corrupt/`. `ark verify --cloud` checks every backup in the cloud tier the same way, fails when the tier holds no backup, and with `--max-age` fails when the newest backup that passed is older.
- **Decryptability** is proven only where the identity is: run `ark verify --identity <file>` on a trusted machine on a schedule (for example monthly), which also decrypts and checks every dump and manifest.

## 12 Checklist for an app

- [ ] Postgres 18.
- [ ] Compose: the `ark` service with its explicit `environment:` list, the `ark_backups` volume with its fixed name and the `ark_state` volume, read-only source mounts, the egress network when a cloud tier or external source is used, `depends_on` with `service_started`, and the hardening settings `read_only`, `tmpfs`, `cap_drop` and `security_opt` (section 3).
- [ ] Env: Ark's keys from the [README](../README.md#env-keys) in the app's env file and its env example; `ARK_URL` for the backend.
- [ ] Entrypoint: ensure the role, the pre-migration dump through Ark, migrate, send the sources (section 6). Remove any own `pg_dump`.
- [ ] Backend: an Ark client behind a port; sources with a stored generation, sent on start, on every storage change and hourly; a move pauses the backups (section 5.2); status, config, runs and backups for the tab; an alert mail on problems; nothing when `ARK_URL` is empty, which only development uses.
- [ ] Storage: files written by rename; a read-only key or SAS for Ark; exclude prefixes for anything that is not app data.
- [ ] Frontend: the Storage and backup tab (section 7).
- [ ] Remove the app's own backup scheduler, backup list, download and restore, if it has them.
- [ ] Compose: the `ark-restore` service with the restore variables, the `dir` sources mounted read-write, its healthcheck disabled and the same hardening settings (section 8).
- [ ] Entrypoint: open the database when the restore waits for the app (section 6).
- [ ] Docs: the restore steps for this app through the stack variables, the write keys a restore needs for each bucket source, the NAS setup.
- [ ] Test end to end on the dev stack: a nightly run, a manual run, a restore test, a pre-migration dump, a restore into the database with files, a move of the data host while runs happen, Ark down while the app runs, the app down while Ark runs.
