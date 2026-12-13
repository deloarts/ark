---
description: Run a read-only codebase audit across the dimensions below
argument-hint: [dimension or scope, e.g. data-safety, tests, src/ark/restore]
---

Run a READ-ONLY audit of the Ark codebase (`src/ark/`, `tests/`, `docker/`, `.github/`, `docs/`). Do not modify any source file. Do not commit anything.

## Scope

Arguments given: `$ARGUMENTS`

- If `$ARGUMENTS` names a dimension (see the list below), audit only that dimension across the whole codebase.
- If `$ARGUMENTS` names a path (e.g. `src/ark/restore`, `src/ark/store`), audit all applicable dimensions but restrict findings to that path.
- If `$ARGUMENTS` is empty, run a broad audit across all dimensions.

Dimensions:
- architecture: module boundaries (`api` → `run`/`restore`/`verify` → `store`/`sources`/`postgres`/`crypto`/`cloud` → `state`, `settings`, `errors`), no import cycles, no HTTP or FastAPI types below `api`
- data safety: anything that can lose or corrupt a backup or the app's data. That covers the content store and its catalog, the order of writes (contents before manifest before index), pruning and retention floors, verify and quarantine, the cloud push and object lock, the restore journal, swap and file writes, and the pause and restore gates
- concurrency: the run lock and the restore lock, the scheduler thread, state writes from the server and the one-shot containers, atomic file writes, interrupted runs and their recovery
- subprocesses: `pg_dump`, `pg_restore`, `age` and `rclone`, covering exit codes, stderr draining, kill on error, timeouts, and the child environment (no secret beyond what the child needs)
- code duplication
- code rot
- typing hygiene (mypy strict, no `Any` leaks, no unexplained `type: ignore`)
- performance: memory on large sources and dumps (streaming, no whole-file reads), re-hashing, the state files written per run and per progress tick
- API surface: the HTTP contract against `openapi/openapi.json` and `docs/interface.md` (endpoints, status fields, problem codes, error bodies), and backward compatibility for apps
- logging discipline: redaction, levels, no secret or full path of user data in a line
- docs against code: `README.md` env keys, `docs/interface.md`, `docs/OPERATIONS.md` and `CHANGELOG.md` against what the code does
- tests: missing cases on the data-safety paths, tests that cannot fail, integration coverage against Postgres 18, S3 and rclone
- dead code and dependencies
- container and release: `docker/ark.Dockerfile` (pinned bases, non-root, healthcheck, multi-arch), workflows, versioning
- industry standard
- complexity (cognitive complexity via complexipy)

## Before starting

Read existing audit output files in `.audit/audit-<date>` first. They track residual items and conventions already accepted from the prior audit. Read `CLAUDE.md` and the `contract` skill for the rules the code must follow.

## Method

1. Fan out parallel read-only Explore (or general-purpose) subagents, one per dimension in scope. Each subagent searches and reads only, with no edits.
2. Before reporting any finding, verify it: it must cite a concrete `file:line`, and you must re-check that file:line yourself (or have the subagent re-check) before it goes in the report. Do not report a finding you have not personally verified.
3. Cross-check candidate findings against any earlier audit report the user points to and drop duplicates.
4. Run only local, read-only checks: `make gates`, `env -u VIRTUAL_ENV poetry run pytest -q`. Integration tests (`make test-integration`) only when a finding needs proof; they start throwaway containers and remove them.

### Complexity dimension

Measured, not searched: run `env -u VIRTUAL_ENV poetry run complexipy src --output-format json --output <scratchpad>/complexipy.json --quiet --ignore-complexity` (when complexipy is missing, run it with `pipx run complexipy` or report that it is not installed). From the JSON report:
- Totals: function count, mean, distribution buckets (0-5, 6-10, 11-15, 16-25, 26-40, >40), count above 15 and above 25, max.
- Per package (`api`, `run`, `restore`, `store`, `sources`, `state`, `crypto`, `cloud`, `postgres`, `verify`): count above 15 and max.
- Top 15 functions and top 8 files by summed complexity, with `file::function` and the score.
- If a prior audit folder has `complexipy.json`, diff the two: functions that crossed 15 or 25, and functions that grew by 5 or more. Report as findings: every function above 40 is medium, the group above 25 is one medium finding listing them, and growth since the last audit is its own finding. Copy the JSON into the audit folder as `complexipy.json` so the next audit can diff against it.

## Output

Write a report to `.audit/audit-<today's date>/` (create the folder; use `YYYY-MM-DD` for today). Structure:
- Findings ranked by severity (high/medium/low).
- Each finding in the work-package style: **Findings** (what and why), **Files** (file:line references), **Approach** (how it would be fixed), **Risk**, **Effort**.

Then send the user a short summary: dimension(s) covered, count of findings by severity, and the report path. Do not include the full report inline unless the user asks.

Hard constraints: this is read-only. Do not edit, create, or delete any source file. Do not run `git add`/`git commit`. The only file you write is the audit report itself. Never point a check at a real database, bucket or backup folder.

## Models

Minimize token usage. Don't assume anything.
