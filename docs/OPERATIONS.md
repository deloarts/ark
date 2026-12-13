# Operating Ark

How to install Ark next to an app, copy its backups to a NAS, set up the optional cloud bucket, restore, and rotate keys. [interface.md](interface.md) is the reference for everything an app sees; this guide is for the person who runs the servers.

- [1 What runs where](#1-what-runs-where)
- [2 Installing Ark next to an app](#2-installing-ark-next-to-an-app)
- [3 The encryption key](#3-the-encryption-key)
- [4 The off-site copy on a NAS](#4-the-off-site-copy-on-a-nas)
- [5 Verify on the NAS](#5-verify-on-the-nas)
- [6 The cloud tier](#6-the-cloud-tier)
- [7 Restore](#7-restore)
- [8 Rotating tokens, passwords and keys](#8-rotating-tokens-passwords-and-keys)
- [9 Updates](#9-updates)
- [10 Raspberry Pi](#10-raspberry-pi)
- [Advanced: signed indexes](#advanced-signed-indexes)

## 1 What runs where

| Where | What | Holds |
| --- | --- | --- |
| The app's server | the app, its Postgres 18, one `ark` service per app, a Resilio Sync container | the `ark-backups-<app>` volume of each app, Ark's keys in the app's env file, never the age identity |
| The NAS | Resilio Sync receiving read-only, scheduled Btrfs snapshots, the scheduled `ark verify` | a copy of every app's backups and their history |
| A cloud bucket (optional) | nothing runs there | encrypted archives under object lock |
| A trusted machine | a monthly `ark verify --identity` | the age identity, besides the password manager |

The server never reaches the NAS's snapshots, and nothing on the NAS can change the server. The age identity is never on the server, so a stolen server or backup folder reveals nothing when encryption is on.

## 2 Installing Ark next to an app

The app must run Postgres 18 and implement its side of the interface (the role, the sources, the pre-migration dump and the settings tab, [interface.md section 12](interface.md#12-checklist-for-an-app)).

1. **Ark's keys.** Add them to the app's env file: `.env` next to its compose file on a shell, or the stack variables in Portainer. The [README](../README.md#env-keys) lists every key; a first installation needs these three, each generated once and stored in the password manager:

   ```bash
   openssl rand -hex 32   # ARK_TOKEN
   openssl rand -hex 32   # ARK_SECRET_KEY
   openssl rand -hex 32   # ARK_DB_PASSWORD
   ```

   Add `ARK_AGE_RECIPIENT` from section 3 when local archives are to be encrypted, and the `ARK_CLOUD_*` keys from section 6 for the cloud tier. A self-signed bucket (`tls_verify: false`) works only on a host with a private address, such as `seaweedfs` on the stack's network. The backend reads `ARK_TOKEN` and `ARK_DB_PASSWORD` from the same file and gets `ARK_URL=http://ark:8080` in its compose block.

2. **The compose service.** Add the `ark` service with its explicit `environment:` list, the `ark_backups` volume with its fixed name, the `ark_state` volume and the read-only source mounts as [interface.md section 3](interface.md#3-deployment) shows, and the `ark-restore` service from [interface.md section 8](interface.md#8-restore), with the image pinned to a minor such as `ghcr.io/deloarts/ark:v0.1`. The image is public, so no registry login is needed. Both volumes are created by Docker; nothing is prepared on the host.

3. **Start and check.** `docker compose up -d`, or **Update the stack** in Portainer. The backend's entrypoint creates the role and sends the sources; the settings tab then sends the configuration. Until it does, Ark reports `not_configured` and its healthcheck is unhealthy, which is expected. Then:

   ```bash
   docker compose ps ark            # healthy once configured and backed up
   docker compose logs ark
   ```

   In Portainer the same is Containers → `<app>-ark-1`, its health and its Logs.

   Ark runs the day's missed slot as a scheduled run about two minutes after it starts; health turns healthy once that run has succeeded. A run started with **Back up now** in the app's Storage and backup tab is a good test, but it does not count for `backup_too_old`, which only a scheduled run clears.

4. **When a run fails.** The run's error in the tab and in `docker compose logs ark` names the cause. A run never waits forever on a child process: `pg_dump` waits at most 10 minutes for a table lock and is stopped when it sends no data for 30 minutes (`dump_failed`), rclone gives up on a bucket that does not connect within 30 seconds or moves no data for 5 minutes (`source_unreachable`), and `pg_restore` in the restore test is stopped after one hour plus 30 minutes per GiB of the database (`restore_test_failed`). A full or failing backup volume ends the run with `write_failed`, a failing age with `encryption_failed`, a signing key in `/state` that cannot be read with `signing_failed` (rotate it, [Advanced: signed indexes](#advanced-signed-indexes)). A stored source list that `ARK_SECRET_KEY` cannot decrypt, after a rotation without `ARK_SECRET_KEY_PREVIOUS`, fails every run with `state_key` instead of backing up no files; set the old key as `ARK_SECRET_KEY_PREVIOUS`, or let the app send its sources again, which stores them under the new key. A bucket source's error in the tab is one fixed reason, such as access denied; rclone's own line, which may quote the provider's answer, is only in Ark's log. A run that was killed leaves a plaintext dump or a throwaway cluster in `/state/tmp` at most until the next run, which removes them first.

## 3 The encryption key

Encryption uses an [age](https://age-encryption.org) key pair. Ark holds only the public key (the recipient), so it writes archives it cannot read.

Create the pair on a trusted machine, never on the server:

```bash
age-keygen -o ark-identity.txt
# Public key: age1...
```

Put the public key into `ARK_AGE_RECIPIENT`. Store `ark-identity.txt` in the password manager and keep a second copy offline, such as a printout or a USB stick in a safe. Without it, encrypted backups cannot be restored, by anyone. One pair may serve every app. `ark serve` checks the recipient with age at start and refuses to start with `ARK_AGE_RECIPIENT is not a valid age recipient`, so a typo shows in the container's log right away instead of failing the first night.

## 4 The off-site copy on a NAS

A backup on the same machine does not survive a failed disk, a fire or a compromised server, so each app's backup volume is copied to a NAS, ideally in another building.

**Rules for any sync tool.**

1. Sync one way, from the server to the NAS. The NAS must not be able to change or delete anything on the server, or a mistake or ransomware there reaches the server too.
2. Ignore `*.partial`. Ark writes every file under a `.partial` name first and renames it once it is complete, so a half-written file is never worth copying.
3. A mirror is not a history. When Ark prunes an old backup, a mirror removes it too. The NAS keeps the history with its own snapshots.

Never sync a Postgres or SeaweedFS volume of a running app; Ark's folder is the only thing that needs copying.

**Resilio Sync on the server.** Run it as a container next to the apps. The official `resilio/sync` image ships only an x86-64 build, so on an ARM machine use the LinuxServer.io image, which is built for amd64 and arm64. Run it as a compose project (or Portainer stack) of its own, one per server, so updates of an app's compose file never touch it. It mounts every app's backup volume as an external volume, by the fixed name the app's compose file gives it. The mount is read-write because Resilio keeps its folder metadata in a `.sync` directory inside the shared folder, which Ark ignores; the volumes belong to UID 1000, which `PUID` matches:

```yaml
services:
  resilio-sync:
    image: lscr.io/linuxserver/resilio-sync:<version tag>
    restart: unless-stopped
    environment:
      PUID: "1000"
      PGID: "1000"
      TZ: Etc/UTC
    ports:
      - "127.0.0.1:8888:8888"
      - "55555:55555/tcp"
      - "55555:55555/udp"
    volumes:
      - resilio_config:/config
      - ark_backups_app_a:/sync/app-a
      - ark_backups_app_b:/sync/app-b

volumes:
  resilio_config:
  ark_backups_app_a:
    external: true
    name: ark-backups-app-a
  ark_backups_app_b:
    external: true
    name: ark-backups-app-b
```

Pick a version tag rather than `latest`, so an update is a deliberate change. The web UI has no login until someone creates the account it asks for on first start, and whoever reaches it first can create that account and read every folder key; the image takes no variable that sets the credentials in advance. So the account is created before the UI is reachable from anywhere else: the UI listens on the server's loopback address only, and you reach it through an SSH tunnel (`ssh -L 8888:localhost:8888 <server>`) and create the account right away. This is the only supported way: never publish port 8888 on another address, not even for a moment or on a network that seems private, since whoever reaches the UI before the account exists owns every folder key. A server run only from Portainer needs SSH access for this one step; keep the UI on `127.0.0.1` afterwards and use the tunnel for every later change. Then add each `/sync/<app>` as a folder and add `*.partial` to its `.sync/IgnoreList`. Port 55555 carries the sync traffic and has to be reachable from the NAS; Resilio falls back to its relay servers when it is not.

**Resilio Sync on the NAS.** Connect the folder with its **read-only** key, which satisfies rule 1, into a dedicated shared folder such as `/volume1/ark`. Files the server deletes or replaces move to `.sync/Archive` on the NAS; the snapshots below are the real history, so the archive may stay short.

**Snapshots on the NAS.** The shared folder lives on a Btrfs volume with scheduled read-only snapshots that nothing on the server can reach:

- On Synology, Snapshot Replication with a schedule of at least one snapshot a day, retention of for example 30 daily and 12 monthly snapshots, and *immutable snapshots* for at least 14 days where DSM offers them, so even an administrator account on the NAS cannot delete them early.
- On another Btrfs system, `btrbk` or a cron job with `btrfs subvolume snapshot -r` on a schedule, with a retention of its own.

Plan the space: the snapshots keep what Ark prunes, so the NAS needs room for the server's backups plus the snapshot history.

**Other sync tools.** Syncthing works with a "Send Only" folder on the server, "Receive Only" on the NAS and `*.partial` in `.stignore`. rsync works when the NAS pulls on a schedule without `--delete`: `rsync -a --exclude '*.partial' --exclude '.sync/' <server>:/var/lib/docker/volumes/ark-backups-myapp/_data/ /volume1/ark/myapp/`.

## 5 Verify on the NAS

**This task is required.** It is the alert that still works when the server, Ark or the sync is gone. It runs the same image on the NAS against its copy, needs neither Ark's state nor the identity, and fails when a complete backup does not match its index, an `index.json` cannot be read, an index is not signed by a trusted key when signed indexes are in use, or the newest complete backup is older than `--max-age`. A run whose files are still arriving counts as in transit for 6 hours.

**An unreadable index** (`index_unreadable` on the server, an `index.json cannot be read` line from verify) stops all pruning and all hiding in the cloud tier until it is resolved, so nothing that backup names can be lost. Copy the backup's `index.json` back from a NAS snapshot or the cloud tier, or, when the backup is not needed, remove its directory by hand. The next run prunes as usual.

Run it daily, one command per app, at a time well after the sync of the night's backup:

```bash
docker run --rm --network none \
  --volume /volume1/ark/myapp:/backups:ro \
  ghcr.io/deloarts/ark:v0.1 verify --root /backups --max-age 26h
```

Backups without a signature pass verify silently, since unsigned is the normal state; with signed indexes, add the trusted keys as [Advanced: signed indexes](#advanced-signed-indexes) describes.

A non-zero exit code is a failure and must reach a person. On Synology, create the task in Control Panel → Task Scheduler as a user-defined script with *Send run details by email* and *only when the script terminates abnormally*. Elsewhere, wrap it in a cron job or a systemd timer that mails on failure.

Use the same or a newer Ark version on the NAS than on the server, and update both together. A NAS that cannot run arm64 or amd64 containers can mount its share read-only on another machine that runs the command.

**Decryptability** is proven only where the identity is. Once a month, run verify with the identity on the trusted machine against a copy or a read-only mount of the NAS folder:

```bash
docker run --rm --network none \
  --volume /mnt/ark/myapp:/backups:ro \
  --volume "$PWD/ark-identity.txt:/run/identity.txt:ro" \
  ghcr.io/deloarts/ark:v0.1 verify --root /backups --identity /run/identity.txt
```

## 6 The cloud tier

Optional. Ark pushes the encrypted archives and contents of every run to an S3 bucket with versioning and object lock, so someone who takes over the server can hide backups behind delete markers but cannot destroy them before the lock expires. The cloud tier requires `ARK_AGE_RECIPIENT`.

Before relying on a provider, check that it offers S3 versioning, object lock in compliance mode, `PutObjectRetention`, SHA-256 object checksums (`x-amz-checksum-sha256`, returned by `HeadObject` with checksum mode) and lifecycle rules for noncurrent versions. Ark sends each object's hash as its checksum, so the bucket refuses bytes that changed on the way, and uses the checksum to recognise its own objects when `/state` holds no record of them.

**The bucket.**

1. Create a bucket per server or per app with **object lock enabled**. Most providers allow this only at creation, and it turns on versioning, which must stay on.
2. Set a default retention in **compliance mode**, for example 30 days. Compliance mode cannot be shortened or removed by anyone, the account owner included. Ark locks every object it uploads in compliance mode in any case, so a bucket whose default is governance mode still gets compliance locks from Ark.
3. Add lifecycle rules: remove noncurrent versions after the lock period plus a day, remove expired delete markers, and abort incomplete multipart uploads after one day.

**The key.** A key for Ark alone, limited to this bucket, with exactly these rights:

| Allowed | Why |
| --- | --- |
| `s3:ListBucket`, `s3:ListBucketVersions` | find what is already there, read older versions |
| `s3:GetObject`, `s3:GetObjectVersion` | verify and restore |
| `s3:PutObject` | upload |
| `s3:PutObjectRetention`, `s3:GetObjectRetention` | extend the lock of every object a kept backup needs |
| `s3:DeleteObject` | prune by creating delete markers |
| `s3:GetBucketVersioning`, `s3:GetBucketObjectLockConfiguration` | the start-up check |

Not allowed: `s3:DeleteObjectVersion`, `s3:BypassGovernanceRetention`, `s3:PutBucket*`, `s3:PutObjectLegalHold`, `s3:PutLifecycleConfiguration` and anything outside this bucket. With AWS, as a policy:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:ListBucketVersions", "s3:GetBucketVersioning", "s3:GetBucketObjectLockConfiguration"],
      "Resource": "arn:aws:s3:::BUCKET"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:PutObjectRetention", "s3:GetObjectRetention", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::BUCKET/*"
    }
  ]
}
```

**Ark's keys.** Add to the app's env file (or the stack variables):

```bash
ARK_CLOUD_ENDPOINT=https://s3.<region>.<provider>
ARK_CLOUD_REGION=<region>
ARK_CLOUD_BUCKET=<bucket>
ARK_CLOUD_PREFIX=myapp/
ARK_CLOUD_ACCESS_KEY_ID=<key id>
ARK_CLOUD_SECRET_ACCESS_KEY=<secret>
ARK_CLOUD_LOCK_DAYS=30
```

`ARK_CLOUD_LOCK_DAYS` is at least the bucket's default retention. `ARK_CLOUD_REGION` defaults to `us-east-1`, which providers that ignore the region accept. The `ark` service needs the egress network ([interface.md section 3](interface.md#3-deployment)). After a restart, use the test button in the app's tab (`POST /v1/cloud/test`), which checks the key, the versioning and the lock.

The lock period is how long an attack can go unnoticed before old versions start to expire. The daily verify on the NAS and the app's alert mail must therefore reach a person well within it.

Ark hides only backups this installation pushed. A `cloud_foreign` warning names backups in the bucket that it neither keeps nor ever pushed, typically those of a lost server after a new one took over the bucket, or keys someone else wrote. Ark keeps them and the contents their index names; once they are no longer needed, hide them by hand with delete markers, or bring their folders back into the backup folder. The `index.json` of each backup sits in the bucket in plaintext, with the database name and the row count of every table; everything else is encrypted.

## 7 Restore

The `ark-restore` service, its variables and what it does are in [interface.md section 8](interface.md#8-restore). The runbook around it:

**Which backup.** Pick the newest backup from before the damage, from the list in the app's backup tab. After a lost server or a damaged folder, the NAS's snapshots hold older states of the whole folder.

**On the same server, from Portainer.**

1. Stacks → the app → Editor. Add the variables `ARK_RESTORE_BACKUP` and `ARK_RESTORE_CONFIRM`, both with the backup id, and `ARK_RESTORE_REQUEST` with the current UTC time such as `2026-12-12T09:30Z`. For an encrypted backup add `RESTORE_AGE_IDENTITY` with the identity's content from the password manager; for an `s3` or `azure` source, where it is written back and the write keys (`ARK_RESTORE_SOURCE_<SOURCE>_ENDPOINT`, `_BUCKET`, `_ACCESS_KEY_ID`, `_SECRET_ACCESS_KEY`, or `_CONTAINER` and `_SAS_URL` for Azure), typed from the password manager rather than copied from the app. The log prints the destination beside the endpoint and bucket the backup read; check that they belong together before the swap. Add `ark-restore` to `COMPOSE_PROFILES`.
2. Update the stack. Portainer starts `<app>-ark-restore-1`, which waits for a running backup, checks the backup, takes a backup of the current state and restores.
3. Containers → `<app>-ark-restore-1` → Logs. A restore that stops before the swap changes nothing; the log says why. After a failed file restore, fix the cause, set `ARK_RESTORE_REQUEST` to the current time again and update the stack: the files are written again, the database stays as restored.
4. When the log ends with "restore finished", restart the backend container. Its entrypoint opens the database, and Ark resumes its backups.
5. Remove the restore variables, `RESTORE_AGE_IDENTITY` above all, and the profile, and update the stack. Check the app.
6. The previous database stays as `<db>_before_restore_<time>` until the next restore replaces it. Whatever the app wrote after the backup can be looked up there.

With a shell, the same works with the variables in the env file and `docker compose --profile ark-restore up -d`, or interactively with `ark restore`.

**After a lost server.**

1. Set up the new server with the app at the same version, the **same app secrets** as the old one (such as the keys it uses to sign sessions and encrypt stored secrets) and Ark's keys from the password manager in the app's env file.
2. Deploy the stack once, so Docker creates the `ark-backups-<app>` volume, then stop `ark`.
3. Copy the app's folder from the NAS into `/var/lib/docker/volumes/ark-backups-<app>/_data` with rsync or scp, from a snapshot when the newest state is damaged, and give it to UID 1000. The sync never runs the other way, so this needs someone with access to the server's disk. `ark` stays stopped until the copy is complete: a run during the copy would see a half folder, and its housekeeping could prune what is not there yet.
4. Start `ark` again and restore as above. The backup of the current state is of an empty database and can be skipped with `ARK_RESTORE_SAFETY_BACKUP=skip`.
5. Set up Resilio again with a **new** folder key, and connect the NAS to a new folder, so the old copy stays untouched until the new server's backups are verified.

**From the cloud tier**, when the NAS copy is lost too and nobody can reach the server's disk: restore as above with `ARK_RESTORE_FROM=cloud` added to the variables, and the ark service's `ARK_CLOUD_*` keys and `RESTORE_AGE_IDENTITY` passed to `ark-restore`. The service reads the backup straight from the bucket and checks every object against its SHA-256 before it changes anything. Name the backup by its folder name, as `ark restore --from-cloud --list` prints it: `<run id>` for a run, `<run id>_<revision>` for a pre-migration dump. On a new server `/state` holds no record of the index versions Ark uploaded; with signed indexes and `ARK_TRUSTED_SIGNING_KEYS` set from the password manager ([Advanced: signed indexes](#advanced-signed-indexes)), the service takes the newest version of the backup's `index.json` that a trusted key signed, so a version someone else uploaded later is skipped. Without trusted keys the service takes the oldest version of the backup's `index.json`, which under object lock is the one Ark uploaded first, since someone with the cloud key can only add newer versions. When the bucket holds versions with different contents, the log shows a warning that lists them with their id, upload time and SHA-256, and `ark restore --from-cloud --list` marks such backups with the number of index versions. To take another version, take the hash of the genuine one, for example from the copy of `index.json` on the NAS (`sha256sum index.json`), set it as `ARK_RESTORE_CLOUD_INDEX_SHA256` and start the restore again with a new `ARK_RESTORE_REQUEST`; `ark restore --from-cloud --index-sha256 <hash>` does the same from a shell. Pin the hash as well for a backup id that Ark may never have pushed, since someone with the cloud key can plant the first index under a new id. A `cloud_index_unknown` problem on a running server means someone with the cloud key wrote an index: rotate the cloud key (section 8) and keep the record in `/state`, which still names the versions Ark uploaded. With a shell, copying the app's prefix into the volume with rclone and running `ark verify --root <folder> --identity <file>` first works as well. Objects hidden behind delete markers, or overwritten, are reachable with rclone's `--s3-version-at <time>` from before the attack.

## 8 Rotating tokens, passwords and keys

Every rotation is done in the app's env file on the server (the stack variables in Portainer), followed by a restart of the named services; no API call changes them.

| What | How |
| --- | --- |
| `ARK_TOKEN` | Move the current value to `ARK_TOKEN_PREVIOUS`, set a new `ARK_TOKEN`, and restart `ark` and the backend, which both read the file. Remove `ARK_TOKEN_PREVIOUS` and restart `ark` again. |
| `ARK_SECRET_KEY` | Move the current value to `ARK_SECRET_KEY_PREVIOUS`, set a new key and restart `ark`, which re-encrypts its stored secrets on that start. Then remove `ARK_SECRET_KEY_PREVIOUS`. |
| The `ark_backup` password | Set the new `ARK_DB_PASSWORD`. Restart the backend first, whose entrypoint sets the role's password, then `ark`. |
| The age key pair | Create a new pair (section 3), set the new `ARK_AGE_RECIPIENT` and restart `ark`. The next run copies every content again under the new key, so backups from then on need only the new identity. Older backups stay encrypted to the old key: keep the old identity until the last of them is pruned, locally and in the cloud, and pass both identities to `restore` and `verify` until then. |
| The signing key | Only with signed indexes; [Advanced: signed indexes](#advanced-signed-indexes) describes the rotation. |
| The cloud key | Create a new key with the same rights, set it in the env file, restart `ark`, run the cloud test, then revoke the old key at the provider. |
| The Resilio folder key | Only when it may have leaked: create a new folder on the server, connect the NAS to it, and remove the old one. |

Rotate the token and the cloud key whenever someone who had access to the server's env files or the stack's variables leaves, and the age key pair when the identity may have been exposed.

## 9 Updates

Apps pin the image to a minor (`vX.Y`), so `docker compose pull ark && docker compose up -d ark` brings the newest patch. Moving to a new minor is a change of the tag; read its CHANGELOG section first, since before 1.0 a minor may need changes in the app. Update the image on the NAS together with the server's, or before it.

Every release carries a signed provenance attestation. To check that an image was built by the release workflow of this repository:

```bash
gh attestation verify oci://ghcr.io/deloarts/ark:v0.1.0 --repo deloarts/ark
```

## 10 Raspberry Pi

Ark runs on a Raspberry Pi 4 or 5 with a **64-bit** operating system, such as Raspberry Pi OS 64-bit or Ubuntu Server for arm64; `uname -m` must print `aarch64`. There is no image for a 32-bit system (`armv7l`), and Docker reports `no matching manifest` there.

- Put Docker's data, and with it the backup volumes, on an SSD over USB, not on the SD card: a nightly run writes the full dump, and SD cards wear out and fail without warning.
- 4 GB of memory or more. The weekly restore test starts a throwaway Postgres inside Ark's container next to the app's own; schedule the backup hour when the app is quiet.
- Keep the clock right (systemd-timesyncd or chrony): run ids, retention and the 26-hour health limit depend on it.
- The LinuxServer.io Resilio image (section 4) runs on arm64; the official one does not.

## Advanced: signed indexes

Optional hardening. The history of the backups is protected first by the NAS snapshots (section 4) and the cloud tier's object lock (section 6); signed indexes add a check that someone who can write the backup folder, the Resilio peer, the NAS copy or the bucket did not rewrite a backup together with its index. Without them nothing is signed and nothing fails.

**Turning it on.** Run `docker compose exec ark ark signing-key` once (or the same command in the container's console in Portainer). It creates an Ed25519 key in Ark's state volume (`/state/signing-key.pem`, readable only by Ark, never logged and never in the backup folder) and prints its public half, a line such as `ark-ed25519:3q2-7w...` that is safe to share; running it again prints the same key. From the next run on, Ark signs every index it writes as `index.json.sig`, locally and in the cloud, and its log names the key at every start (`Ark signs its indexes with ark-ed25519:...`). The index holds the hash of every other file of a backup, so a valid signature proves that nobody rewrote the backup after Ark wrote it. A key file that is present but cannot be read fails every run with `signing_failed`; rotate it as below. Each app has its own key.

**Trusted keys.** Keep the public key offline with the age identity: it is what tells a genuine backup from a forged one after the server is gone. Set it as `ARK_TRUSTED_SIGNING_KEYS` (several keys separated by commas) for the `ark` and `ark-restore` services and add it to the verify task on the NAS with `--env ARK_TRUSTED_SIGNING_KEYS=ark-ed25519:...`; `ark verify` and `ark restore` also take `--trusted-key`. With the list set, verify fails on an index no listed key signed and every restore refuses it (`index_unsigned`); a line `index.json is not signed by a trusted key` or `does not match its signature` from verify means someone rewrote an index together with the files it names, so restore from a NAS snapshot from before the change. Without the list, verify only lists unsigned indexes, such as those from before the key existed.

**Rotation.** Run `ark signing-key --rotate` in the `ark` container. It replaces the key in `/state` and prints the previous and the new public key. Store the new one offline and add it to `ARK_TRUSTED_SIGNING_KEYS` everywhere. For a routine rotation, keep the previous key in the list until the last backup it signed is pruned, locally (`retention.keep_days`, at least `keep_min` backups), on the NAS and in the cloud (`ARK_CLOUD_LOCK_DAYS`); during that window anyone who holds the previous private key can still sign an index that verify and restore accept. When `/state` may have been read by someone else, remove the previous key from the list at once instead and start a backup (`POST /v1/runs`), which the new key signs: verify on the NAS then fails on every older backup until retention prunes it, and restore refuses them with `index_unsigned`. To restore one of them, take it from a NAS snapshot from before the exposure, where nobody could have rewritten it, and give its signing key to that one restore only (`ARK_TRUSTED_SIGNING_KEYS` of `ark-restore`, or `ark restore --root` on the copy). A lost or damaged `/state` has no key until `ark signing-key` runs again; handle it like a rotation after an exposure.
