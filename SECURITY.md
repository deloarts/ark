# Security policy

Ark holds the most sensitive copy of every app it backs up: database dumps with password hashes and stored secrets, and every uploaded file. Reports about it are welcome and taken seriously.

## Reporting a vulnerability

Report it privately through [GitHub's private vulnerability reporting](https://github.com/deloarts/ark/security/advisories/new), never in a public issue, discussion or pull request. Include the version, what an attacker needs (network access to the internal API, the token, access to the backup folder or the bucket) and the steps to reproduce. The aim is to answer within a week.

Leave real tokens, passwords, access keys and age identities out of the report; describe them instead.

## Supported versions

Only the newest minor release gets fixes. A fix ships as a new patch release of that minor; older releases are not patched, so keep the pinned `vX.Y` tag current.

## Scope

In scope, among others:

- Anything that lets a caller without the token use the API, or a caller with the token read a secret, redirect a backup, change the age recipient or the cloud destination, or go below the retention floors.
- A secret in a response, a log line, a run record, an error message, the index or the manifest.
- Plaintext written under a final file name when encryption is on.
- A restore or verify that accepts damaged or substituted data without reporting it.
- Writes outside `/backups` and `/state`, or reads outside the configured sources.
- Weaknesses in the image, such as a vulnerable package with a fix available.

## What the cloud tier reveals

The dump, the manifest and every content in the cloud bucket are age-encrypted, but each backup's `index.json` is stored there in plaintext, next to its signature, so that a restore can check every object before it decrypts anything. Whoever can read the bucket learns the database name, the row count of every table, the number and sizes of the contents and the SHA-256 of their plaintext, which confirms whether a known file is among them. Restrict read access to the bucket accordingly.

## What protects the history

The primary protection of the backup history is outside the server: the NAS keeps its own snapshots of the one-way copy, and the cloud tier stores every object under an object lock that nobody, not even the cloud key, can shorten. Whoever can write the backup folder, the Resilio peer or the bucket can delete, damage or replace backups; verify reports that, and the snapshots and locked versions keep the earlier state.

## Signed indexes, an optional hardening

The operator can turn on signed indexes with `ark signing-key`, which creates a key in Ark's state volume; Ark then signs every index, and the index holds the hash of every other file of a backup. With `ARK_TRUSTED_SIGNING_KEYS` set as well, someone who can write the backup folder, the Resilio peer, the NAS copy or the cloud bucket, but cannot read Ark's state volume, can no longer rewrite an index together with its manifest, dump and contents so that verify passes, nor make a restore take such a backup, nor make a cloud restore take a newer index version they uploaded. They can still remove backups or files, copy an older genuine backup in place of a newer one, or replay a genuine signed index that is still on disk. Without a key or without the variable, unsigned indexes are accepted. Whoever can read `/state` on the server can sign as Ark, and a rotated key stays trusted for as long as it remains in `ARK_TRUSTED_SIGNING_KEYS`; after a suspected exposure, remove the previous key at once and restore older backups only from NAS snapshots taken before it, as the section "Advanced: signed indexes" of `docs/OPERATIONS.md` describes.

## The cloud index

A cloud restore without a record in `/state` takes the operator's pin, else with `ARK_TRUSTED_SIGNING_KEYS` the newest version a trusted key signed, else the oldest version of the backup's `index.json`. The object lock keeps that first version, so someone holding the cloud key, an app included, cannot replace the index of a backup Ark already pushed, only add newer versions, which the restore lists in a warning. They can however plant an index under a backup id Ark has not pushed yet, which then is the oldest version when that backup is pushed later. For certainty, pin the index's SHA-256 from the NAS copy or set trusted signing keys. The cloud copy of `index.json` is plaintext.

Out of scope: an attacker who already controls the server's root account or Ark's env file. The design limits what such an attacker can destroy (the off-site copy with its snapshots and the cloud tier's object lock), and a report that shows those limits failing is in scope.
