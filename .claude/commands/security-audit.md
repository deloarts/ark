---
description: Run a read-only security audit of the codebase
argument-hint: [scope, e.g. api | restore | dependencies | container | a path]
---

Run a READ-ONLY security audit of the Ark codebase. Do not modify any source file. Do not commit anything. Use local tools only; never send source code, diffs, or file contents to any external service.

This audits the whole codebase. To review only the pending changes on the current branch, use the built-in `/security-review` skill instead; it is the lighter tool for that job.

## Scope

Arguments given: `$ARGUMENTS`

- If `$ARGUMENTS` is empty, run a full audit across every dimension.
- If `$ARGUMENTS` is `dependencies`, audit dependency advisories only.
- If `$ARGUMENTS` is `container`, audit `docker/`, `.github/workflows/` and the compose examples in the docs only.
- Otherwise treat `$ARGUMENTS` as a dimension name or a path (e.g. `src/ark/restore`) and restrict findings to it.

## Threat model in short

Ark runs beside one app, on the app's internal network, with its port never published. The app holds the shared token and may configure sources, schedule and retention, but must never be able to: read or restore a backup through Ark, redirect or re-key the backups (age recipient and cloud tier are env only), shorten retention below the floors, make Ark write to its sources, or reach other hosts through Ark beyond the sources it declares. A restore is started only by the operator through env (`ark-restore`), never by the app. Read `docs/interface.md` section 2 for the full trust table.

## Dimensions

- **AuthN (api)**: every route but `/v1/health` requires the bearer token; constant-time comparison; the rotation slot `ARK_TOKEN_PREVIOUS`; error bodies identical for a wrong and a missing token; no route that downloads or restores.
- **Authority of the app**: what an app with the token can do. Check retention floors, config validation, `accept-shrink`, the pause (bounded, expiring), source definitions (dir paths confined below `/sources/`, no `..`, no symlink escape; s3 endpoints and azure SAS URLs only read; account keys refused), and that nothing the app sends can change the recipient, the cloud tier or the backup folder.
- **SSRF and egress**: Ark contacts s3 and azure endpoints the app declares (source checks, listing, reading). Check scheme validation, timeouts, redirects, TLS verification defaults, and whether an endpoint on the internal network or a metadata address can be abused to make Ark probe or exfiltrate.
- **Injection**: SQL identifiers through `psycopg.sql` only, never string-built; subprocess arguments as lists, never through a shell; rclone remotes and paths built from app input; manifest paths on restore (traversal, absolute paths, symlinks in targets).
- **Secrets and sensitive data**: env secrets, state encryption with `SecretBox` and key rotation, redaction of logs, run records, journal entries, status and error bodies, rclone and pg_restore child environments, `RESTORE_AGE_IDENTITY` written to a temporary file (permissions, removal), secrets on command lines.
- **Cryptography**: age usage (recipient only, identity never stored), stored-form and plaintext hashes, verify with and without the identity, manifest and index integrity, what an attacker with write access to the backup folder or the NAS copy can and cannot do undetected.
- **Restore safety**: exactly-once journal, nonce window, the confirmation pair, owner credentials only from env, write credentials restore-only, the database closed until the app opens it, the kept database.
- **Ransomware and tamper resistance**: the cloud tier's object lock and versioning, who can delete what, the NAS copy, pruning that an app or attacker could trigger.
- **Container and supply chain**: non-root UID, no extra capabilities, pinned base images and GitHub Actions by digest, image signing or provenance, SBOM, dependabot, the security-scan workflow.
- **DoS**: request body sizes, unbounded lists in sources and config, run history and journal growth, disk filling through sources.
- **Dependencies**: run `pipx run pip-audit` (or `env -u VIRTUAL_ENV poetry run pip-audit` when installed) against the lock file, and report plainly if no tool is available rather than guessing at results. Check the image's OS packages only through tools already installed locally.

## Before starting

Read existing audit output files in `.audit/security-audit-<date>` first. They track residual items and conventions already accepted from the prior audit. Read `SECURITY.md` and `docs/interface.md` section 2.

## Method

1. Fan out parallel read-only Explore (or general-purpose) subagents, one per dimension in scope. Each subagent searches and reads only, with no edits.
2. Before reporting any finding, verify it: it must cite a concrete `file:line`, and you must re-check that file:line yourself (or have the subagent re-check) before it goes in the report. Do not report a finding you have not personally verified.
3. Cross-check candidate findings against any earlier audit report the user points to and drop duplicates.

## Output

Write a report to `.audit/security-audit-<today's date>/` (create the folder; use `YYYY-MM-DD` for today). Structure:
- Findings ranked by severity (critical/high/medium/low).
- Each finding: **Finding** (what, and a concrete attack scenario: who can do what they shouldn't), **Files** (file:line references), **Approach** (how it would be fixed), **Risk**, **Effort**.
- Describe attack scenarios in prose. Do not write working exploit payloads into the report.

Then send the user a short summary: count of findings by severity and the report path. Do not include the full report inline unless the user asks.

Hard constraints: this is read-only. Do not edit, create, or delete any source file. Do not run `git add`/`git commit`. Use only local tools; never transmit code to an external service. The only files you write are the audit report files.

## Models

Use model `haiku` to investigate the codebase. Minimize token usage. Don't assume anything.
