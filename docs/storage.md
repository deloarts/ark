# Storage in the apps that use Ark

This page is the common storage model of the web apps that Ark backs up. Each app implements it in its own code; the model keeps them alike, so that Ark sees the same sources, the operator meets the same settings tab, and a fix in one app carries over to the others. [interface.md](interface.md) is the contract with Ark itself; this page covers what lies on the app's side of it.

## 1 Stores and settings

An app keeps uploaded files in one of three stores, named by their provider:

| Provider | Where the bytes are | Ark source |
| --- | --- | --- |
| `postgres` | A table of the app's database. | `{"id": "db", "kind": "database"}`, which every list holds anyway |
| `local` | One file per content below a folder, a named volume mounted at a fixed path in the backend. | `{"id": "local", "kind": "dir", "path": "/sources/local"}` |
| `s3` | One object per content in an S3 bucket: the bundled SeaweedFS or any S3 service. | `{"id": "s3", "kind": "s3", ...}` |

An app may leave `postgres` out when its files are too large for the database.

- **The connection lives in the env file.** `STORAGE__LOCAL_DIR`, `STORAGE__ENDPOINT_URL`, `STORAGE__BUCKET_NAME`, `STORAGE__REGION`, `STORAGE__ACCESS_KEY` and `STORAGE__SECRET_KEY`. The settings tab shows them read-only, the secret only as configured or not. Changing them means editing the file and restarting.
- **The choice of store lives in the database.** `STORAGE__PROVIDER` only seeds a fresh database. After that, only the switch in the settings tab changes the active store, so a restored database keeps the store its files are in.
- **One key pair.** The app sends Ark the same S3 key pair it uses itself, so the operator keeps one set of storage keys in one env file. Ark never writes to a source. A restore writes the files back with the keys from the restore service's own variables (interface.md section 8), which the compose file fills from the same `STORAGE__*` keys.

## 2 The registry

Every content belongs to one row of a registry table, which records the store it is in (`storage`) and its SHA-256 (hex, 64 characters), one pair per variant when a content has several (an original and a thumbnail). The key a content is stored under is derived from the row and never changes; a move changes only the store. Reads and deletes always use the store the row names, never the active one, so files in an old store stay readable until they are moved.

The SHA-256 is recorded on upload, filled in for older rows in the background, and served as the content's `ETag`.

## 3 The switch and the move

The settings tab offers **move here** for every usable store. The switch:

1. pauses Ark for 60 minutes and sends the source list with the target added (interface.md sections 4.6 and 5.2). When Ark is configured and either step fails, the switch is refused;
2. makes the target the active store in one transaction with the start of a move, under an exclusive lock on the storage settings row. Every upload holds that row with a shared lock, so no upload is halfway between the old and the new store;
3. confirms the source list again after the commit.

The move then runs in the background, in whichever backend process holds its lease. The lease is renewed by a background task and checked against the database clock. For every content, the mover locks the row, copies the bytes to the target while it computes the SHA-256, reads them back and compares, points the row at the target, commits, and only then deletes the old copy. Every content stays readable throughout. A content that fails is listed with its reason (`missing`, `read_failed`, `write_failed`, `verify_failed`, `hash_mismatch`) and stays where it was; **move remaining here** tries the failed ones again. A switch to another store during a move supersedes it. A restart resumes it.

Around the move, the app's move hook keeps Ark out of the way:

- `started` renews the pause and waits up to 15 minutes until `run_in_progress` is false. When a backup outlasts that, or Ark does not answer, the move waits for the next check. It moves nothing meanwhile.
- `running` renews the pause in the background, at most once a minute. When every renewal failed for so long that the pause may end within ten minutes, the move stops until `started` succeeds again. A backup must never run while files change place.
- `finished` sends the new list, confirms with `accept-shrink` every source the move emptied or thinned that is still listed, and ends the pause, even when the other steps fail.

**Check every file** reuses the move's machinery without a target: it reads every content from its own store, compares the SHA-256 and lists the damaged and missing ones.

## 4 The source list

The list holds `db` always, and `local` and `s3` while that store is active or still holds a content. `local` and `s3` are `immutable: true` where the app writes every content once under a fresh key; a store an app overwrites under a fixed key sends `immutable: false`. An `s3` source sends `path_style: true`, an empty `prefix` and the `exclude` prefixes of anything in the bucket that is not app data.

The app stores the generation together with an HMAC of the full list, secrets included, keyed with the app's own secret, and raises the generation only when the HMAC changes. It sends the list after its migrations on every start, around every switch and move as above, and once an hour from one process: the first process each hour notes the time under a row lock, and the others skip their turn. On `409 stale_generation` it reads `GET /v1/sources`, stores Ark's generation plus one and sends again; on `503 state_busy` it tries again a little later.

## 5 Alerts

Ark sends no mail. Once an hour, in the same turn as the source list, the app reads `GET /v1/status` and mails every user who may change the settings when a problem of severity `error` appears, and again each day while any persists. An Ark that does not answer counts as such a problem. The record of what was mailed is kept under a row lock, so several processes send one mail.

## 6 Boot

The entrypoint does the duties of interface.md section 6. The backend itself then refuses to start only for a mistake in the env file: an S3 endpoint without both keys or the other way round, or the sample secret outside development. A store that does not answer, or that still holds contents but is no longer configured, is logged and shown as not available, so its contents can still be moved elsewhere.

## 7 API and tab

The same paths in every app, under its API prefix, with the settings permissions (which require two-factor authentication):

| Request | Purpose |
| --- | --- |
| `GET /storage` | The active store, per store whether it is configured and usable with its count and bytes, the read-only connection, and the newest move or check with its progress, current content and failures. |
| `POST /storage/switch {provider}` | Starts a switch. `422` for an unusable target, `409` while a move to the same target runs, `502 storage_switch_held` when Ark could not pause. |
| `POST /storage/check` | Starts a check of every content. `409` while a move or check runs. |
| `GET /backups` | Ark's status, configuration, source list, newest runs and kept backups in one answer, or `enabled: false` without `ARK_URL`. |
| `PUT /backups/config`, `POST /backups/runs`, `GET /backups/runs/{id}`, `POST /backups/sources/{id}/accept-shrink`, `POST /backups/cloud/test` | Passed on to Ark. Its refusals keep their meaning (`run_in_progress`, `paused`, `not_found`); anything else is a fixed `502`. |

The tab has the two parts of interface.md section 7. The storage part polls every second while a move or check runs; the backup part polls a run every two seconds.
