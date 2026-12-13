<h1><img src="docs/assets/logo-wordmark.svg" alt="ark" width="320"></h1>

Save your data from the flood.

Ark is a backup sidecar for web apps that keep their data in Postgres and their uploaded files in the database, a local folder, an S3 bucket such as SeaweedFS, or Azure Blob storage. One container runs next to each app and offers it a small HTTP API on the internal network. The app tells Ark where its files are, even while it moves them between providers, and configures the schedule, encryption and an optional cloud copy from its own settings page.

Every night Ark dumps the database, stores each file once under its hash with a manifest of the run, prunes what no kept backup needs, and reports through the API and a Docker healthcheck. Every week it proves that the newest backup restores. Its output is a plain folder per app that a sync tool copies one way to a NAS, and optionally an encrypted copy in a cloud bucket that nobody can delete before its time.

- Connecting an app: [docs/interface.md](docs/interface.md)
- Running it, the NAS, the cloud bucket and restoring: [docs/OPERATIONS.md](docs/OPERATIONS.md)

The image `ghcr.io/deloarts/ark` runs on linux/amd64 and linux/arm64 and backs up Postgres 18.

## How it works

<details open>
<summary><b>Backup</b>: how a run dumps the database and copies the files</summary>

Ark never reads the database's volume. It connects as the read-only role `ark_backup`, exports a snapshot and lets `pg_dump` read exactly that snapshot, so the dump and the row counts stored next to it describe the same moment. The files are copied before and after the dump, so a file that changed while the dump ran is caught as well.

1. Copy the files from every source into the content store.
2. Connect as `ark_backup`, check that the server runs Postgres 18, open a read-only transaction and export its snapshot.
3. Stream `pg_dump -Fc --snapshot` into `dump.pgdump.partial`, encrypted with age when a recipient is set, then sync it and rename it to `dump.pgdump` (`dump.pgdump.age` when encrypted).
4. Count the rows of every table in the same snapshot.
5. Copy the files again to catch what changed during the dump.
6. Write the manifest and the signed index with the hashes and the row counts.
7. On the restore test day, restore the dump into a throwaway Postgres 18 and compare the row counts.
8. Push to the cloud bucket and prune what no kept backup needs.

A lock that is not granted in time or a `pg_dump` that stops sending data ends the run as failed, which the healthcheck and the API's status show. A run that fails before its index is written leaves no folder behind. The image ships the Postgres 18 server as well as the client because the weekly restore test needs a database of its own: it restores the newest dump into a temporary cluster in Ark's state folder, never into the app's database.

</details>

<details>
<summary><b>Files</b>: how the files of every source are copied into the content store</summary>

Every file content is stored once under the SHA-256 of its plaintext, and every run writes a manifest that names which path held which content. A file that did not change costs no copy, and a changed file becomes a new content while the old one stays as long as a kept manifest names it.

1. Pick a reader for each source the app reported: a `dir` source is walked below `/sources` without following links, an `s3` or `azure` source is listed and read through rclone, and a `database` source needs no copy because the dump holds it.
2. List the files with their path, size and change key (the file's metadata for a folder; size, time and MD5 for a bucket), skipping `*.partial` files and excluded paths.
3. Reuse the known hash without reading the file when its key matches the last run and its content is still in the store.
4. Otherwise stream the file into `files/.incoming/*.partial`, hashing it and encrypting it with age when a recipient is set.
5. Read the file again when it changed while it was read; one changed after the listing is taken as it was read, one that keeps changing is left out and reported as `file_changing` while the rest of the source is copied, and one deleted since the listing is skipped.
6. Drop the copy when its hash is already in the store, or rename it to `files/<2 hex>/<sha256>` otherwise; a content under its final name is never overwritten.
7. Repeat the pass after the database dump to catch what changed while it ran.
8. Flag a source that lists no files, or fewer than half, when a kept run listed files for it, so a broken mount or an emptied bucket is noticed before retention prunes the older copies.
9. Write the manifest with the source, path, size and hash of every file, and name every content it uses in the signed index.

</details>

<details>
<summary><b>Restore</b>: how a backup comes back into the database and the sources</summary>

A restore runs as the one-shot `ark-restore` service, started by stack variables so it works from Portainer without a shell ([docs/interface.md section 8](docs/interface.md#8-restore)). The backup is loaded into a side database and checked there first, so nothing happens to the live database until the restored copy is known to be good.

1. Check the request: the backup id given twice must match, the request time must be less than an hour old, and the request must not have run before.
2. Take the run lock, so no backup runs meanwhile, and settle what an interrupted restore left behind.
3. Check the index signature against `ARK_TRUSTED_SIGNING_KEYS` when it is set, then the dump, the Postgres version and the files without changing anything.
4. Back up the current state, unless `ARK_RESTORE_SAFETY_BACKUP=skip` is set.
5. Create `<db>_restore` beside the live database, decrypt the dump and load it with `pg_restore`, then compare the row counts with the index. On any failure `<db>_restore` is dropped and the live database is unchanged.
6. In one transaction, rename `<db>` to `<db>_before_restore_<time>` and `<db>_restore` to `<db>`.
7. Write the files back to every source while the database stays closed.
8. Leave the database closed until the app's entrypoint opens it; then the restore is complete and backups resume.

A failure before the swap leaves the live database exactly as it was, and the previous database is kept as `<db>_before_restore_<time>` after it. If writing the files fails, the database stays closed and a new request writes only the files. The restore logs in as the database owner from `RESTORE_PGUSER`, never with the read-only backup role or with credentials Ark has stored.

</details>

## Env keys

Ark has no env file of its own. Each app adds these keys to the env file it already has (`.env` next to its compose file, or the stack variables in Portainer), and its compose file passes them to the `ark` and `ark-restore` services by name, so Ark never holds the app's own secrets ([docs/interface.md section 3](docs/interface.md#3-deployment)). Keep the file out of every synced folder and its values in the password manager. A key set to an empty string, as compose writes `${NAME:-}` for an unset variable, counts as unset and takes its default.

| Key | Required | Meaning |
| --- | --- | --- |
| `ARK_TOKEN` | yes | Shared secret of Ark and the app's backend, at least 32 random characters (`openssl rand -hex 32`). The backend reads the same key. |
| `ARK_TOKEN_PREVIOUS` | no | Accepted as well during a rotation; remove it once both sides run with the new token. |
| `ARK_SECRET_KEY` | yes | Encrypts the credentials Ark stores in its state, at least 32 random characters, different from every key of the app. |
| `ARK_SECRET_KEY_PREVIOUS` | no | Decrypts during one start, after which Ark re-encrypts everything with the new key. |
| `ARK_DB_PASSWORD` | yes | The password of the read-only role `ark_backup`. The app's entrypoint sets it on the role; Ark logs in with it. |
| `ARK_AGE_RECIPIENT` | no | An age public key. When set, local archives and contents are encrypted. |
| `ARK_CLOUD_ENDPOINT`, `ARK_CLOUD_REGION`, `ARK_CLOUD_BUCKET`, `ARK_CLOUD_PREFIX`, `ARK_CLOUD_ACCESS_KEY_ID`, `ARK_CLOUD_SECRET_ACCESS_KEY`, `ARK_CLOUD_LOCK_DAYS` | no | The cloud tier ([docs/OPERATIONS.md section 6](docs/OPERATIONS.md#6-the-cloud-tier)). The endpoint, the bucket and both access keys turn the tier on and must be set together, along with `ARK_AGE_RECIPIENT`; with none of the four set there is no cloud tier, and the other three keys are ignored. The region defaults to `us-east-1`, the prefix to `<ARK_APP>/` and the lock to 30 days. |
| `ARK_TRUSTED_SIGNING_KEYS` | no | Optional hardening for signed indexes, which the operator turns on with `ark signing-key`: the public keys whose signature an index must carry, separated by commas, as `ark signing-key` prints them (`ark-ed25519:...`). When it is set, verify reports an error for, and every restore refuses, a backup whose index no listed key signed; unset, unsigned indexes are accepted ([docs/OPERATIONS.md, Advanced: signed indexes](docs/OPERATIONS.md#advanced-signed-indexes)). |
| `ARK_LOG_LEVEL` | no | One of `DEBUG`, `INFO`, `WARNING`, `ERROR` and `CRITICAL`, case-insensitive, `INFO` by default; any other value stops Ark at start with `invalid_settings`. |
| `ARK_PORT` | no | The port of the HTTP API, `8080` by default. A changed port must also go into the backend's `ARK_URL`. |
| `ARK_APP`, `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` | set in the compose file | The app's name (`app` by default, used for the default cloud prefix) and the connection of the read-only role, which the compose file sets directly and fills `PGPASSWORD` from `ARK_DB_PASSWORD` ([docs/interface.md section 3](docs/interface.md#3-deployment)). `PGPORT` defaults to `5432`. |
| `RESTORE_PGUSER`, `RESTORE_PGPASSWORD` | for a restore | The database owner, whom the restore writes as. Usually the app's own owner keys. |
| `ARK_RESTORE_BACKUP`, `ARK_RESTORE_CONFIRM`, `ARK_RESTORE_REQUEST`, `ARK_RESTORE_FILES`, `ARK_RESTORE_TARGET_<SOURCE>`, `ARK_RESTORE_SOURCE_<SOURCE>_*` (the endpoint, bucket, region or container and the write keys of a bucket source), `ARK_RESTORE_SAFETY_BACKUP`, `ARK_RESTORE_ALLOW_INCOMPLETE`, `ARK_RESTORE_FROM`, `ARK_RESTORE_CLOUD_INDEX_SHA256`, `RESTORE_AGE_IDENTITY` | for a restore | Set only while a restore is requested; [docs/interface.md section 8](docs/interface.md#8-restore) describes them. Remove them afterwards. |

The image fixes `ARK_BACKUP_DIR`, `ARK_STATE_DIR`, `ARK_SOURCES_ROOT` and `ARK_PG_BIN` to `/backups`, `/state`, `/sources` and the Postgres 18 binaries; they are not for apps to set.

The app's backend reads the whole env file, so it can read these keys, though no request it sends can change them. [docs/interface.md section 2](docs/interface.md#2-responsibilities-and-trust) says what that means for the cloud key and the age identity.

## Development

Python 3.13 with Poetry. `make setup` installs the dependencies, `make test` runs the unit tests, `make test-integration` the tests against a throwaway Postgres 18, `make gates` the linters, the type check and the OpenAPI check, and `make image` builds the image. Changes reach `main` as squash-merged pull requests whose CI passed; the pull request template asks whether anything an app can see changes.

## Releases

Releases are cut from a release branch with `scripts/release_start.sh X.Y.Z` and published when its pull request is merged, after a backup and restore smoke test on both platforms. The versioning rules and the flow are in [docs/RELEASING.md](docs/RELEASING.md), the changes in [CHANGELOG.md](CHANGELOG.md), and how to report a vulnerability in [SECURITY.md](SECURITY.md).

## License

Ark is source-available under the [DELOARTS License (DAL) 1.0.0](LICENSE.md). You may use, change and share it for noncommercial purposes. Any commercial use needs a separate commercial license from license@deloarts.com.
