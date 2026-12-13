#!/usr/bin/env bash
# Run an Ark image the way an app does, before it is published, and prove
# that a backup it takes comes back. The image starts next to an empty
# Postgres 18 with a few tables and a folder of files mounted as a dir
# source, with throwaway secrets. The script configures it through the HTTP
# API with the token, sends the sources, triggers a manual run and a restore
# test and waits for both and for the first scheduled run to succeed, then
# checks /v1/health and runs
# `verify` on the backup folder the way the NAS does, without /state or
# secrets. It then changes the database, stops Ark, restores the backup with
# the image's `restore` command into the same database and into a folder,
# and compares the row counts and every file with what was backed up. Last,
# it runs the one-shot `restore-request` hardened like the ark-restore
# service, opens the database as the app's entrypoint does and waits until
# Ark marks the restore completed.
# Everything it started is removed afterwards, also on failure, which prints
# the containers' logs first. Used by release.yml's smoke job; runs locally
# against any image, a local build included.
#
# Usage: scripts/smoke_release_images.sh IMAGE [VERSION]
#
#   IMAGE            the image reference, by digest in CI
#   VERSION          the version GET /v1/status must report (optional)
#   SMOKE_PORT       host port of Ark's API, bound to 127.0.0.1
#                    (default 18088)
#   SMOKE_TIMEOUT    seconds each wait may take, the start and every run
#                    (default 600)
#   SMOKE_PLATFORM   linux/amd64 or linux/arm64: runs every container as that
#                    platform and checks that Ark runs on it (default: the
#                    host's own; another platform needs QEMU registered)
#
# Needs docker, curl and python3. The image's entrypoint takes Ark's
# subcommands (`serve` by default, `verify`, `restore`, `restore-request`), as the interface's
# restore commands use it.
set -euo pipefail

USAGE="usage: smoke_release_images.sh IMAGE [VERSION]"
IMAGE="${1:?$USAGE}"
EXPECTED_VERSION="${2:-}"
PORT="${SMOKE_PORT:-18088}"
TIMEOUT="${SMOKE_TIMEOUT:-600}"
PLATFORM="${SMOKE_PLATFORM:-}"
POSTGRES_IMAGE="postgres:18@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328"

# The machine name `uname -m` prints inside a container of the platform.
case "$PLATFORM" in
  "") EXPECTED_MACHINE="" ;;
  linux/amd64) EXPECTED_MACHINE=x86_64 ;;
  linux/arm64) EXPECTED_MACHINE=aarch64 ;;
  *)
    echo "::error::SMOKE_PLATFORM must be linux/amd64 or linux/arm64, not '$PLATFORM'." >&2
    exit 1
    ;;
esac
if [[ -n "$PLATFORM" ]]; then
  # Every docker run below, Postgres included, pulls and runs this platform.
  export DOCKER_DEFAULT_PLATFORM="$PLATFORM"
fi

API="http://127.0.0.1:$PORT/v1"
NAME="ark-smoke-$$"
NETWORK="$NAME"
PG="$NAME-postgres"
ARK="$NAME-ark"
STATE="$NAME-state"
WORK="$(mktemp -d)"
DB=smoke

fail() {
  echo "::error::$1" >&2
  exit 1
}

key() {
  openssl rand -hex 32
}

ok=false
cleanup() {
  if [[ "$ok" != true ]]; then
    echo "Smoke test failed; the containers' logs follow." >&2
    for container in "$ARK" "$PG"; do
      echo "----- $container" >&2
      docker logs "$container" >&2 2>&1 || true
    done
  fi
  docker rm --force --volumes "$ARK" "$PG" >/dev/null 2>&1 || true
  docker volume rm "$STATE" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" >/dev/null 2>&1 || true
  # Ark writes the backups and the restored files as UID 1000, which the
  # user running this script may not be, so a root container removes them.
  docker run --rm --volume "$WORK:/work" --entrypoint sh "$POSTGRES_IMAGE" \
    -c 'rm -rf /work/backups /work/restored /work/restored-request' >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

# Every secret goes into a file that only this user reads and reaches the
# containers through --env-file or a header file, never through a command
# line, where other processes could read it.
umask 077
db_password="$(key)"
ark_password="$(key)"
token="$(key)"
cat >"$WORK/postgres.env" <<ENV
POSTGRES_USER=$DB
POSTGRES_PASSWORD=$db_password
POSTGRES_DB=$DB
ENV
cat >"$WORK/ark.env" <<ENV
ARK_TOKEN=$token
ARK_SECRET_KEY=$(key)
PGPASSWORD=$ark_password
ENV
cat >"$WORK/restore.env" <<ENV
RESTORE_PGUSER=$DB
RESTORE_PGPASSWORD=$db_password
ENV
printf 'Authorization: Bearer %s\n' "$token" >"$WORK/auth.header"
umask 022

# The folder Ark writes to must be writable for its UID 1000; the restored
# files land in a second one.
mkdir -p "$WORK/files" "$WORK/backups" "$WORK/restored"
chmod 0777 "$WORK/backups" "$WORK/restored"

# --- helpers ---------------------------------------------------------------

psql_db() {
  docker exec -i "$PG" psql -X -q -v ON_ERROR_STOP=1 -U "$DB" -d "$1" "${@:2}"
}

# Prints the HTTP status, and writes the body to $WORK/body.json.
api() {
  local method="$1" path="$2" data="${3:-}"
  local args=(-sS -o "$WORK/body.json" -w '%{http_code}' -X "$method" -H "@$WORK/auth.header")
  if [[ -n "$data" ]]; then
    args+=(-H 'Content-Type: application/json' --data "$data")
  fi
  curl "${args[@]}" "$API$path"
}

# Reads a value from $WORK/body.json with a Python expression on `d`.
body() {
  python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); v = eval(sys.argv[2]); print(json.dumps(v) if isinstance(v, (dict, list, bool)) or v is None else v)' \
    "$WORK/body.json" "$1"
}

expect_status() {
  local expected="$1" actual="$2" what="$3"
  if [[ "$actual" != "$expected" ]]; then
    fail "$what answered $actual, not $expected: $(cat "$WORK/body.json" 2>/dev/null || true)"
  fi
}

wait_for_api() {
  local deadline=$((SECONDS + TIMEOUT)) code
  while ((SECONDS < deadline)); do
    if [[ "$(docker inspect --format '{{.State.Running}}' "$ARK" 2>/dev/null)" != true ]]; then
      fail "The Ark container stopped."
    fi
    code="$(curl -s -o /dev/null -w '%{http_code}' "$API/health" || true)"
    if [[ "$code" == 200 || "$code" == 503 ]]; then
      return 0
    fi
    sleep 2
  done
  fail "Ark's API did not answer within ${TIMEOUT}s."
}

# Waits until the run is no longer queued or running and fails unless it
# succeeded.
wait_for_run() {
  local id="$1" deadline=$((SECONDS + TIMEOUT)) code state
  while ((SECONDS < deadline)); do
    code="$(api GET "/runs/$id")"
    expect_status 200 "$code" "GET /v1/runs/$id"
    state="$(body 'd["state"]')"
    case "$state" in
      succeeded) return 0 ;;
      failed) fail "Run $id failed: $(cat "$WORK/body.json")" ;;
    esac
    sleep 3
  done
  fail "Run $id did not finish within ${TIMEOUT}s: $(cat "$WORK/body.json")"
}

# Waits for the scheduler's first run, which starts two minutes after Ark
# because the newest daily slot has no scheduled run yet, and fails unless it
# succeeds. Only a scheduled run keeps Ark healthy (backup_too_old).
wait_for_scheduled_run() {
  local deadline=$((SECONDS + TIMEOUT)) code id
  while ((SECONDS < deadline)); do
    code="$(api GET '/runs?limit=20')"
    expect_status 200 "$code" "GET /v1/runs"
    id="$(body 'next((r["id"] for r in d if r["trigger"] == "scheduled"), "")')"
    if [[ -n "$id" ]]; then
      echo "Scheduled run $id started."
      wait_for_run "$id"
      return 0
    fi
    sleep 5
  done
  fail "No scheduled run started within ${TIMEOUT}s."
}

start_run() {
  local code
  code="$(api POST /runs "{\"trigger\": \"$1\"}")"
  expect_status 202 "$code" "POST /v1/runs ($1)"
  body 'd["id"]'
}

# Exact row counts of the seeded tables, one "table count" per line.
row_counts() {
  psql_db "$DB" -A -t -F ' ' <<'SQL'
SELECT 'customers', count(*) FROM customers
UNION ALL SELECT 'documents', count(*) FROM documents
UNION ALL SELECT 'audit.events', count(*) FROM audit.events
ORDER BY 1;
SQL
}

# --- the database and the files --------------------------------------------

echo "Starting Postgres 18 and $IMAGE${PLATFORM:+ as $PLATFORM}."
docker network create "$NETWORK" >/dev/null
docker run --detach --name "$PG" --network "$NETWORK" --network-alias postgres \
  --env-file "$WORK/postgres.env" "$POSTGRES_IMAGE" >/dev/null

deadline=$((SECONDS + TIMEOUT))
until docker exec "$PG" pg_isready -q -U "$DB" -d "$DB" 2>/dev/null; do
  ((SECONDS < deadline)) || fail "Postgres did not become ready within ${TIMEOUT}s."
  sleep 1
done
# The image's first start restarts the server once after initdb; wait until a
# query really runs.
until psql_db "$DB" -c 'SELECT 1' >/dev/null 2>&1; do
  ((SECONDS < deadline)) || fail "Postgres did not accept queries within ${TIMEOUT}s."
  sleep 1
done

# The read-only role an app's entrypoint creates for Ark, and a few tables
# with a sequence, a second schema and binary data.
psql_db "$DB" <<SQL
CREATE ROLE ark_backup LOGIN PASSWORD '$ark_password';
GRANT pg_read_all_data TO ark_backup;
CREATE TABLE customers (id bigserial PRIMARY KEY, name text NOT NULL);
INSERT INTO customers (name) SELECT 'customer ' || n FROM generate_series(1, 1500) AS n;
CREATE TABLE documents (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), data bytea NOT NULL);
INSERT INTO documents (data) SELECT decode(repeat(md5(n::text), 64), 'hex') FROM generate_series(1, 200) AS n;
CREATE SCHEMA audit;
CREATE TABLE audit.events (at timestamptz NOT NULL DEFAULT now(), what text);
INSERT INTO audit.events (what) SELECT 'event ' || n FROM generate_series(1, 300) AS n;
SQL
before_counts="$(row_counts)"

# Files as an app writes them: nested, one large, one with a space in its
# name, and one half-written .partial file that Ark must skip.
mkdir -p "$WORK/files/ab/cd" "$WORK/files/ef"
head -c 4096 /dev/urandom >"$WORK/files/ab/cd/first"
head -c 1 /dev/urandom >"$WORK/files/ab/second"
head -c 5242880 /dev/urandom >"$WORK/files/ef/large"
printf 'plain text\n' >"$WORK/files/ef/with space.txt"
cp "$WORK/files/ab/cd/first" "$WORK/files/ef/duplicate of first"
head -c 1024 /dev/urandom >"$WORK/files/ef/upload.partial"
chmod -R a+rX "$WORK/files"
expected_files=5

# --- Ark --------------------------------------------------------------------

# Every Ark container runs hardened as docs/interface.md recommends, which
# proves that Ark writes nothing outside its volumes and /tmp.
HARDENING=(--read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true)

docker volume create "$STATE" >/dev/null
docker run --detach --name "$ARK" --network "$NETWORK" "${HARDENING[@]}" \
  --env-file "$WORK/ark.env" \
  --env ARK_APP=smoke --env PGHOST=postgres --env PGDATABASE="$DB" --env PGUSER=ark_backup \
  --volume "$WORK/backups:/backups" \
  --volume "$STATE:/state" \
  --volume "$WORK/files:/sources/local:ro" \
  --publish "127.0.0.1:$PORT:8080" \
  "$IMAGE" >/dev/null
wait_for_api

if [[ -n "$EXPECTED_MACHINE" ]]; then
  machine="$(docker exec "$ARK" uname -m)" || fail "Could not read the Ark container's machine type."
  [[ "$machine" == "$EXPECTED_MACHINE" ]] ||
    fail "Ark runs on $machine, not $EXPECTED_MACHINE ($PLATFORM)."
  echo "Ark runs on $machine."
fi

code="$(curl -sS -o /dev/null -w '%{http_code}' "$API/status")"
[[ "$code" == 401 ]] || fail "GET /v1/status without a token answered $code, not 401."

code="$(api GET /status)"
expect_status 200 "$code" "GET /v1/status"
echo "status: $(cat "$WORK/body.json")"
[[ "$(body 'd["api_version"]')" == 1 ]] || fail "Ark does not report api_version 1."
if [[ -n "$EXPECTED_VERSION" ]]; then
  reported="$(body 'd["ark_version"]')"
  [[ "$reported" == "$EXPECTED_VERSION" ]] || fail "Ark reports version $reported, not $EXPECTED_VERSION."
fi

code="$(api PUT /config '{"schedule": {"hour_utc": 3}, "retention": {"keep_days": 14, "keep_min": 7, "pre_migration_revisions": 5}, "restore_test": {"weekday": 7}}')"
expect_status 200 "$code" "PUT /v1/config"

code="$(api PUT /sources '{"generation": 1, "sources": [{"id": "db", "kind": "database"}, {"id": "local", "kind": "dir", "path": "/sources/local", "immutable": true}]}')"
expect_status 200 "$code" "PUT /v1/sources"
reachable="$(body 'next(s for s in d["sources"] if s["id"] == "local").get("reachable")')"
[[ "$reachable" == true ]] || fail "The dir source is not reachable: $(cat "$WORK/body.json")"

# --- back up ----------------------------------------------------------------

run_id="$(start_run manual)"
echo "Manual run $run_id started."
wait_for_run "$run_id"
echo "run: $(cat "$WORK/body.json")"
[[ "$(body 'd["postgres_version"]')" == 18* ]] || fail "The run did not dump a Postgres 18 database."
[[ "$(body 'd["files_total"]')" == "$expected_files" ]] ||
  fail "The run holds $(body 'd["files_total"]') files, not $expected_files."

test_id="$(start_run restore-test)"
echo "Restore test $test_id started."
wait_for_run "$test_id"
[[ "$(body 'd["restore_test"]')" == passed ]] || fail "The restore test did not pass: $(cat "$WORK/body.json")"

wait_for_scheduled_run

code="$(curl -sS -o "$WORK/body.json" -w '%{http_code}' "$API/health")"
expect_status 200 "$code" "GET /v1/health"
[[ "$(body 'd["healthy"]')" == true ]] || fail "Ark is not healthy: $(cat "$WORK/body.json")"

code="$(api GET /backups)"
expect_status 200 "$code" "GET /v1/backups"
backups="$(cat "$WORK/body.json")"
[[ "$backups" == *"\"$run_id\""* ]] || fail "GET /v1/backups does not list $run_id: $backups"

# The NAS runs verify on its copy of the folder without /state, secrets or
# the database.
docker run --rm "${HARDENING[@]}" --volume "$WORK/backups:/backups:ro" "$IMAGE" verify --root /backups --max-age 26h ||
  fail "verify failed on the backup folder."
echo "verify passed."

# --- restore ----------------------------------------------------------------

# Changes after the backup, which the restore must undo.
psql_db "$DB" <<'SQL'
DELETE FROM customers WHERE id % 3 = 0;
DROP TABLE documents;
INSERT INTO audit.events (what) VALUES ('after the backup');
SQL

docker stop "$ARK" >/dev/null

restore() {
  docker run --rm --network "$NETWORK" "${HARDENING[@]}" \
    --env-file "$WORK/ark.env" --env-file "$WORK/restore.env" \
    --env ARK_APP=smoke --env PGHOST=postgres --env PGDATABASE="$DB" --env PGUSER=ark_backup \
    --volume "$WORK/backups:/backups" \
    --volume "$STATE:/state" \
    --volume "$WORK/restored:/restored" \
    "$IMAGE" restore "$@"
}

listing="$(restore --list)" || fail "restore --list failed."
[[ "$listing" == *"$run_id"* ]] || fail "restore --list does not show $run_id: $listing"

restore "$run_id" --yes --files-to /restored || fail "The restore of $run_id failed."

after_counts="$(row_counts)" || fail "The restored database lacks a table."
[[ "$after_counts" == "$before_counts" ]] ||
  fail "The restored row counts differ. Backed up: $before_counts Restored: $after_counts"
echo "Row counts match: $(tr '\n' ' ' <<<"$after_counts")"

kept="$(psql_db postgres -A -t -c "SELECT count(*) FROM pg_database WHERE datname LIKE '${DB}_before_restore_%'")"
[[ "$kept" == 1 ]] || fail "The database before the restore was not kept as ${DB}_before_restore_*."

# Ark may write the restored files with modes only UID 1000 reads, so a root
# container compares them.
docker run --rm \
  --volume "$WORK/files:/backed-up:ro" --volume "$WORK/restored:/restored:ro" \
  --entrypoint sh "$POSTGRES_IMAGE" -c '
    set -e
    diff -r -x "*.partial" /backed-up /restored/local
    if find /restored -name "*.partial" | grep -q .; then
      echo "a .partial file was backed up" >&2
      exit 1
    fi
  ' || fail "The restored files differ from the backed-up ones."
echo "Restored files match."

# --- Ark after the restore --------------------------------------------------

docker start "$ARK" >/dev/null
wait_for_api
deadline=$((SECONDS + 60))
until [[ "$(curl -s -o /dev/null -w '%{http_code}' "$API/health")" == 200 ]]; do
  ((SECONDS < deadline)) || fail "Ark is not healthy after the restore: $(curl -s "$API/health" || true)"
  sleep 2
done
echo "Ark is healthy after the restore."

# --- the one-shot restore service -------------------------------------------

# Runs `restore-request` hardened as the ark-restore service of
# docs/interface.md, next to the running Ark, with the three request
# variables a user sets in the stack. The files go to a mounted target folder,
# the safety backup runs, and the database stays closed until the "app" opens
# it, after which Ark must mark the restore completed.
psql_db "$DB" <<'SQL'
DELETE FROM customers WHERE id % 5 = 0;
INSERT INTO audit.events (what) VALUES ('before the restore request');
SQL
mkdir -p "$WORK/restored-request"
chmod 0777 "$WORK/restored-request"
nonce="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
docker run --rm --network "$NETWORK" "${HARDENING[@]}" \
  --env-file "$WORK/ark.env" --env-file "$WORK/restore.env" \
  --env ARK_APP=smoke --env PGHOST=postgres --env PGDATABASE="$DB" --env PGUSER=ark_backup \
  --env ARK_RESTORE_BACKUP="$run_id" --env ARK_RESTORE_CONFIRM="$run_id" \
  --env ARK_RESTORE_REQUEST="$nonce" --env ARK_RESTORE_TARGET_LOCAL=/restored-request \
  --volume "$WORK/backups:/backups" \
  --volume "$STATE:/state" \
  --volume "$WORK/files:/sources/local:ro" \
  --volume "$WORK/restored-request:/restored-request" \
  "$IMAGE" restore-request || fail "restore-request of $run_id failed."

code="$(api GET /status)"
expect_status 200 "$code" "GET /v1/status"
[[ "$(body 'd["last_restore"]["state"]')" == awaiting_app_start ]] ||
  fail "The restore request does not wait for the app: $(cat "$WORK/body.json")"
[[ "$(body 'd["last_restore"]["request"]')" == "$nonce" ]] ||
  fail "The last restore is not request $nonce: $(cat "$WORK/body.json")"

# What the app's entrypoint does on its next start.
psql_db postgres -c "ALTER DATABASE $DB WITH ALLOW_CONNECTIONS true" >/dev/null
after_counts="$(row_counts)" || fail "The database restored by restore-request lacks a table."
[[ "$after_counts" == "$before_counts" ]] ||
  fail "restore-request restored other row counts. Backed up: $before_counts Restored: $after_counts"

docker run --rm \
  --volume "$WORK/files:/backed-up:ro" --volume "$WORK/restored-request:/restored:ro" \
  --entrypoint sh "$POSTGRES_IMAGE" -c 'diff -r -x "*.partial" /backed-up /restored' ||
  fail "The files restore-request wrote differ from the backed-up ones."

# Ark settles the journal on its scheduler tick, which starts two minutes
# after Ark and repeats every 30 seconds.
deadline=$((SECONDS + TIMEOUT))
while :; do
  code="$(api GET /status)"
  expect_status 200 "$code" "GET /v1/status"
  [[ "$(body 'd["last_restore"]["state"]')" == completed ]] && break
  ((SECONDS < deadline)) || fail "The restore request did not reach completed: $(cat "$WORK/body.json")"
  sleep 5
done
echo "restore-request completed hardened."

ok=true
echo "Smoke test passed for $IMAGE${PLATFORM:+ on $PLATFORM}."
