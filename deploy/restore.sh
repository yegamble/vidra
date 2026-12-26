#!/usr/bin/env bash
#
# DESTRUCTIVE. Restores a pg_dump archive over the live Vidra database.
#
#   RESTORE_CONFIRM=vidra ./deploy/restore.sh backups/vidra-20260728T030000Z.dump.gz
#   ./deploy/restore.sh --yes backups/pre-deploy-2026-07-28T031500.dump.gz
#
# Options:
#   --yes, -y                 skip the confirmation prompt (see CONFIRMATION)
#   --require-media-consistent require successful hash + deep media verification
#                             before starting apps (recovery acceptance). Timeout
#                             is RESTORE_MEDIA_TIMEOUT, default 24h; positive
#                             integer seconds/minutes/hours, e.g. 36h.
#   --allow-schema-mismatch   proceed even when the SCHEMA PREFLIGHT says the
#                             pinned images cannot reach the dump's schema. Only
#                             do this if you know why: the default refusal exists
#                             because the migrators run AFTER the database has
#                             been dropped and reloaded, so the failure it
#                             prevents is unrecoverable from the script's output.
#   --ipfs-reference-archive F  with IPFS_REFERENCE_ENABLED=true, the reference
#                             node archive to restore. Default: the one backup.sh
#                             wrote with the dump (vidra-ipfs-reference-<stamp>
#                             .tar.gz beside vidra-<stamp>.dump.gz). Missing or
#                             unusable only WARNS; the database restore goes on,
#                             and so does one whose timestamp is not the dump's
#                             (it WARNS that pin ledger and node may disagree).
#
# Accepts either a .dump or a .dump.gz produced by deploy/backup.sh or
# deploy/deploy.sh (both write custom-format archives).
#
# THIS DROPS THE DATABASE. Everything written since the dump is gone — accounts,
# videos, comments, moderation decisions. It refuses to run without an explicit
# confirmation (see CONFIRMATION below).
#
# Why drop-and-create rather than `pg_restore --clean` into a live database:
# --clean issues DROP for each object it knows about, which leaves behind
# anything the dump does not mention (a table added by a migration that ran after
# the dump, for instance) and produces a hybrid schema that then fails migration.
# A fresh database is the only state we can reason about.
#
# Run this at least once against a real dump BEFORE you need it. Neither the 101
# down-migrations nor this path have ever been exercised end to end.
#
# It REFUSES a core/search tag below MIN_EMBEDDED_MIGRATE_TAG (set below): those
# images have no embedded `migrate` subcommand, so the two migrators run after the
# drop would boot API servers that never exit, hanging the restore with the
# database already replaced.
#
# SCHEMA PREFLIGHT. It also refuses, BEFORE the drop, a dump whose schema the
# PINNED images cannot reach — a dump at 137 under VIDRA_CORE_TAG=v0.6.2, whose
# migrator embeds up to 125. Exactly one pairing works and nothing used to check
# it (A38, 2026-09-07): the script dropped the database, reloaded it, and then
# died at "running core migrations" with the site dark and nothing in the output
# saying why. --allow-schema-mismatch overrides.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

ENV_FILE="${ENV_FILE:-env/production.env}"
READY_TIMEOUT="${READY_TIMEOUT:-120}"
JOBS="${RESTORE_JOBS:-4}"

# The FIRST release whose vidra-core / vidra-search images carry the embedded
# `migrate` subcommand. ADJUST THIS AT RELEASE TIME — set it to the tag actually
# cut with the embedded migrator, and never lower it afterwards.
#
# WHY IT IS A HARD GATE, HERE OF ALL PLACES: this script drops the database and
# then runs BOTH migration one-shots to bring the restored dump up to HEAD.
# docker-compose.prod.yml runs them from the SERVICE image, whose compose command
# is `migrate up`, and an OLDER image's main() ignores argv completely and starts
# the API SERVER instead. The one-shot never exits, so the restore HANGS after the
# drop — with the archive already restored but the schema unverified and the site
# still down. Refusing the tag up front is the readable outcome.
# Kept identical in deploy.sh and rollback.sh.
MIN_EMBEDDED_MIGRATE_TAG="v0.2.0"

log() { printf '[restore] %s\n' "$*"; }
die() { printf '[restore] ERROR: %s\n' "$*" >&2; exit 1; }

FORCE=0
ALLOW_SCHEMA_MISMATCH=0
REQUIRE_MEDIA_CONSISTENT=0
RESTORE_MEDIA_TIMEOUT="${RESTORE_MEDIA_TIMEOUT:-24h}"
DUMP=""
KUBO_ARCHIVE=""
KUBO_ARCHIVE_NAMED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y) FORCE=1 ;;
    --allow-schema-mismatch) ALLOW_SCHEMA_MISMATCH=1 ;;
    --require-media-consistent) REQUIRE_MEDIA_CONSISTENT=1 ;;
    --ipfs-reference-archive)
      # Without this check a trailing flag made the loop's `shift` fail, and
      # errexit ended the run silently; `--ipfs-reference-archive --yes` took
      # "--yes" as the archive.
      case "${2:-}" in ''|-*) die "--ipfs-reference-archive needs a file: --ipfs-reference-archive backups/vidra-ipfs-reference-<stamp>.tar.gz" ;; esac
      KUBO_ARCHIVE="$2"; KUBO_ARCHIVE_NAMED=1; shift ;;
    -h|--help) sed -n '2,54p' "$0"; exit 0 ;;
    -*) die "unknown option: $1" ;;
    *)  DUMP="$1" ;;
  esac
  shift
done

if [ "$REQUIRE_MEDIA_CONSISTENT" -eq 1 ]; then
  command -v python3 >/dev/null 2>&1 || die "python3 is required for strict media verification"
  python3 -c 'import re,sys
value=sys.argv[1]
try:
    valid=bool(re.fullmatch(r"[1-9][0-9]*[smh]",value)) and int(value[:-1])*{"s":10**9,"m":60*10**9,"h":3600*10**9}[value[-1]] <= 2**63-1
except ValueError:
    valid=False
sys.exit(0 if valid else 1)' "$RESTORE_MEDIA_TIMEOUT" \
    || die "RESTORE_MEDIA_TIMEOUT must be a positive integer followed by s, m or h within Go duration range"
fi

[ -n "$DUMP" ] || die "usage: $0 [--yes] <dump-file>"
[ -f "$DUMP" ] || die "dump not found: $DUMP"
[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE"

# The prod overlay closes Postgres/Redis/search with the `!reset` / `!override`
# merge tags, which need Compose >= 2.24. An older Compose does not error on
# them — it IGNORES them, sequence-merges the ports, and the `up -d` at the end
# of this script would republish Postgres and Redis on 0.0.0.0 — while the
# database is at its most valuable, freshly restored. Refuse rather than warn.
# Kept identical in deploy.sh and rollback.sh.
require_compose_version() {
  local v major minor
  v="$(docker compose version --short 2>/dev/null || true)"
  [ -n "$v" ] || die "docker compose (v2) not found — 'docker compose version' must work; need >= 2.24"
  v="${v#v}"
  major="${v%%.*}"
  minor="${v#*.}"; minor="${minor%%.*}"
  case "${major}.${minor}" in
    *[!0-9.]*|.*|*.) die "cannot parse docker compose version '$v' — need >= 2.24" ;;
  esac
  if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 24 ]; }; then
    die "docker compose $v is too old. docker-compose.prod.yml uses the !reset/!override merge tags (Compose >= 2.24); an older Compose silently ignores them and leaves Postgres and Redis published on 0.0.0.0. Upgrade the docker-compose-plugin / docker-compose-v2 package before restoring."
  fi
}
require_compose_version

# semver_ge <tag> <floor> — numeric MAJOR.MINOR.PATCH comparison of two vX.Y.Z
# tags. Exit 0 when <tag> >= <floor>, 1 when it is older, and 2 when <tag> is not
# semver-shaped at all (so the caller can say "cannot check" instead of guessing).
# A prerelease/build suffix is ignored on purpose: v0.2.0-rc1 is built from the
# v0.2.0 code and carries the same migrator, so it counts as v0.2.0 here.
# Kept identical in deploy.sh and rollback.sh.
semver_ge() {
  local a="${1#v}" b="${2#v}" i ai bi
  a="${a%%-*}"; a="${a%%+*}"
  b="${b%%-*}"; b="${b%%+*}"
  local -a A B
  IFS=. read -r -a A <<<"$a"
  IFS=. read -r -a B <<<"$b"
  [ "${#A[@]}" -eq 3 ] || return 2
  for i in 0 1 2; do
    case "${A[i]}" in ''|*[!0-9]*) return 2 ;; esac
    ai=$((10#${A[i]}))
    bi=$((10#${B[i]:-0}))
    if [ "$ai" -gt "$bi" ]; then return 0; fi
    if [ "$ai" -lt "$bi" ]; then return 1; fi
  done
  return 0
}

# Refuse a tag whose image predates the embedded `migrate` subcommand — see
# MIN_EMBEDDED_MIGRATE_TAG above for what such an image does to a restore.
# An empty tag is left alone: the compose render reports unset image tags with a
# better message than this can (`${VIDRA_*_TAG:?}`).
# Kept identical in deploy.sh and rollback.sh.
require_embedded_migrate_tag() {
  local what="$1" tag="$2" rc=0
  [ -n "$tag" ] || return 0
  semver_ge "$tag" "$MIN_EMBEDDED_MIGRATE_TAG" || rc=$?
  case "$rc" in
    0) return 0 ;;
    2) die "$what=$tag is not a vMAJOR.MINOR.PATCH tag, so it cannot be checked against the ${MIN_EMBEDDED_MIGRATE_TAG} floor. Releases are semver tags (see 'Cutting a release' in deploy/README.md). An image built before the embedded 'migrate' subcommand ignores the one-shots' 'migrate up' command and boots an API server that never exits, hanging this run with no error. Retag the release, or probe the image by hand and WATCH the output: 'docker compose -f docker-compose.yml -f docker-compose.prod.yml --env-file $ENV_FILE run --rm migrate migrate version' prints 'version=N dirty=false' on an image that has the subcommand, and starts an HTTP server you have to interrupt on one that does not" ;;
  esac
  die "$what=$tag is older than $MIN_EMBEDDED_MIGRATE_TAG, the first release whose image carries the embedded 'migrate' subcommand. docker-compose.prod.yml runs the migration one-shots from the SERVICE image with the command 'migrate up'; an older binary ignores those arguments and starts the API server instead, so the one-shot never exits and this run would HANG after the database has already been dropped and reloaded. Restore with $MIN_EMBEDDED_MIGRATE_TAG or newer pinned in $ENV_FILE. Going further back means also checking out that release's compose files, which drove the golang-migrate CLI container instead."
}

# env_get, is_true and the compose chain live in deploy/lib.sh — every script
# that addresses the running stack must assemble the SAME project. Sourced here,
# after log/die and ENV_FILE, which is the contract lib.sh documents.
# shellcheck source=deploy/lib.sh
. "$REPO_ROOT/deploy/lib.sh"
vidra_maintenance_lock "$REPO_ROOT"

PGUSER="$(env_get POSTGRES_USER vidra)"
PGDB="$(env_get POSTGRES_DB vidra)"
HTTP_PORT="$(env_get HTTP_PORT 8080)"

# Before the confirmation prompt, and long before the drop: the two migrators run
# at the far end of this script, and a tag below the floor would hang there with
# the database already gone. These are the same pins the restored stack comes
# back up on, so gating them here also gates what `up -d` starts at the end.
require_embedded_migrate_tag VIDRA_CORE_TAG   "$(env_get VIDRA_CORE_TAG '')"
require_embedded_migrate_tag VIDRA_SEARCH_TAG "$(env_get VIDRA_SEARCH_TAG '')"

# Sets COMPOSE, EXTERNAL_POSTGRES and EXTERNAL_REDIS.
vidra_compose_chain warn

# This whole script is `docker exec` into the BUNDLED postgres container:
# dropdb, createdb, pg_restore. With VIDRA_EXTERNAL_POSTGRES=true that container
# does not exist, and every step below would fail one after another with
# container-not-found noise instead of one sentence. Refuse before the
# confirmation prompt, not after it. Restoring a managed database is the
# provider's job and deliberately NOT reimplemented here.
if [ "$EXTERNAL_POSTGRES" -eq 1 ]; then
  die "VIDRA_EXTERNAL_POSTGRES=true in $ENV_FILE — external Postgres: use your provider's backup/restore (point-in-time recovery or a snapshot), then bring the stack back with ./deploy/deploy.sh. This script only knows how to restore into the bundled postgres container, which docker-compose.external-postgres.yml keeps stopped. Nothing was changed."
fi

# docker-compose.prod.yml mounts deploy/Caddyfile.local — generated by
# `vidra setup`, gitignored, and NOT the committed deploy/Caddyfile template.
# The file must exist BEFORE `up -d`: a bind-mount source that is missing is
# created by Docker as an empty DIRECTORY, and Caddy then crash-loops on a
# config path that is not a file, i.e. the whole site is down with the app
# containers perfectly healthy. Refusing up front is the readable outcome.
#
# The dirty-template branch is the legacy-install case: a host set up before
# this layout has its real domain hand-edited into deploy/Caddyfile itself.
# Kept identical in deploy.sh, rollback.sh and restore.sh.
caddyfile_template_is_dirty() {
  command -v git >/dev/null 2>&1 || return 1
  git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1 || return 1
  [ -n "$(git -C "$REPO_ROOT" status --porcelain -- deploy/Caddyfile 2>/dev/null)" ]
}
require_caddyfile_local() {
  # An explicit `if`, not `[ -f … ] && return 0`: under `set -e` a failing
  # AND-list is itself a failing command and would kill the script here.
  if [ -f "$REPO_ROOT/deploy/Caddyfile.local" ]; then
    return 0
  fi
  if caddyfile_template_is_dirty; then
    die "deploy/Caddyfile.local is missing and deploy/Caddyfile has UNCOMMITTED edits — this looks like an install from before the managed-Caddy layout, with a real domain hand-written into the template. docker-compose.prod.yml now mounts deploy/Caddyfile.local only. Two ways forward:
  1. keep the hand edits verbatim:  cp deploy/Caddyfile deploy/Caddyfile.local
  2. regenerate from the template:  vidra setup
Option 1 changes nothing about how the site is served, which is what you want mid-incident."
  fi
  die "deploy/Caddyfile.local is missing. docker-compose.prod.yml mounts it (not the committed deploy/Caddyfile template) into the caddy container, and a missing bind-mount source is created as a DIRECTORY, which crash-loops Caddy. Generate it with 'vidra setup'."
}
require_caddyfile_local

# THE BUNDLED POSTGRES MAJOR (postgres_major_check in deploy/lib.sh has the
# measured failure; 'PostgreSQL major upgrades' in deploy/README.md the
# runbook). restore.sh is the tool that RELOADS a database, and after the reload
# it runs the migration one-shot and then `up -d`, both of which recreate
# postgres from the model on disk. If that model names
# a different major than the data directory already running, the recreate is a
# crash loop: a PostgreSQL N server refuses an N-1 data directory, the database
# is down, and nothing this script does afterwards can reach it. deploy.sh and
# rollback.sh already gate on this; the tree #508 warned about ("do not run
# restore.sh from it") must be refused by restore.sh itself, not by the
# operator's memory.
#
# The runbook's own use is NOT a mismatch: dumping with the old major, giving
# the new major an EMPTY volume and restoring into it means the running server
# is already the new major, equal to the image, so the check passes (rc 0). A
# dump taken by an OLDER major is likewise fine — that is what a major upgrade
# is — and is never compared here.
#
# MISMATCH refuses, before the confirmation prompt and long before the drop.
# UNKNOWN only warns: restore is the recovery tool, and a finding may only stop
# what it PREDICTS. An unreadable version (stopped container, orphan volume, an
# image that will not say its major) predicts nothing, and a recovery that is
# blocked by a lint can make an outage longer. The "postgres is not running"
# refusal below still catches the cases where there is nothing to restore into.
require_postgres_major() {
  local rc=0
  # A stale lib.sh (this script copied onto an older install mid-incident) is
  # "not checked", never a refusal: it predicts nothing about the database, and
  # rollback.sh makes the same call.
  if ! declare -F postgres_major_check >/dev/null; then
    printf '[restore] WARNING: the Postgres major was NOT checked: deploy/lib.sh predates postgres_major_check (it is from an older revision than this restore.sh). Continuing.\n' >&2
    return 0
  fi
  postgres_major_check || rc=$?
  case "$rc" in
    0) return 0 ;;
    1) die "REFUSING TO RESTORE: ${PG_MAJOR_FINDING} Nothing was stopped, dropped or restored; the running stack is untouched." ;;
  esac
  printf '[restore] WARNING: the Postgres major was NOT checked: %s Continuing — if the model on disk starts a different major than the data directory is at, the steps after the reload will take the database down.\n' "$PG_MAJOR_FINDING" >&2
}
require_postgres_major

# --- CONFIRMATION --------------------------------------------------------------
# Two accepted forms, because the two callers are different: a human at a
# terminal passes --yes after reading the warning; an automated drill (the
# rehearsal on a throwaway droplet) sets RESTORE_CONFIRM to the database name so
# a copy-pasted command cannot destroy the wrong instance.
if [ "$FORCE" -ne 1 ] && [ "${RESTORE_CONFIRM:-}" != "$PGDB" ]; then
  cat >&2 <<EOF
[restore] REFUSING TO RUN.

  This will DROP the database '${PGDB}' on the stack described by ${ENV_FILE}
  and replace it with the contents of:

      ${DUMP}

  Every row written after that dump was taken will be permanently lost.

  To proceed, either:
      RESTORE_CONFIRM=${PGDB} $0 ${DUMP}
  or:
      $0 --yes ${DUMP}
EOF
  exit 1
fi

# Why the advice is conditional: `up -d postgres` RECONCILES the container with
# the model on disk, i.e. creates or recreates it from the image the tree names.
# That is exactly right for an empty volume that should get the major this tree
# names (the major-upgrade runbook), and for a tree that still matches the data
# directory. It is the crash loop postgres_major_check exists to prevent when
# the tree names a different major than the data an existing volume holds — and
# the check above could not tell when the container is stopped or gone.
require_postgres_running() {
  PG_CID="$("${COMPOSE[@]}" ps -q postgres || true)"
  [ -n "$PG_CID" ] || die "the postgres service is not running. If a postgres container exists but is stopped, start THAT one: ${COMPOSE[*]} start postgres. Run '${COMPOSE[*]} up -d postgres' only if this tree still matches the data directory's PostgreSQL major (nothing newer unpacked or checked out), or the postgres volume is new and empty and this tree names the major you want it initialised with — 'up -d' recreates postgres from the tree on disk, and a different major than an existing data directory crash-loops. See 'PostgreSQL major upgrades' in deploy/README.md. Nothing was changed."
}
require_postgres_running

# --- normalise the archive to an uncompressed file INSIDE the container --------
# pg_restore -j (parallel) requires a SEEKABLE archive: it cannot read from a
# pipe or from stdin. So the dump is decompressed on the host and copied in,
# rather than streamed. The temp files are removed on every exit path.
HOST_TMP="$(mktemp -t vidra-restore.XXXXXX)"
CONTAINER_TMP="/tmp/vidra-restore-$$.dump"
cleanup() {
  rm -f "$HOST_TMP"
  docker exec "$PG_CID" rm -f "$CONTAINER_TMP" "${CONTAINER_TMP}.acl" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# `|| die` on both branches, not just `set -e`. A tampered .gz dies inside gzip
# with "invalid compressed data--crc error" and NOTHING else: `set -e` kills the
# script silently, so the operator reads a CRC error and no line saying the
# restore refused or that the database was left alone (A37-4). The message is the
# whole point of the guard — the exit code was already right.
case "$DUMP" in
  *.gz)
    log "decompressing $(basename "$DUMP")"
    gzip -dc "$DUMP" > "$HOST_TMP" \
      || die "$(basename "$DUMP") could not be decompressed — the archive is truncated or corrupt (gzip's own message is above). Nothing was stopped and nothing was dropped; the stack is still serving. Try another copy of this backup, or an earlier one."
    ;;
  *)
    cp "$DUMP" "$HOST_TMP" \
      || die "$DUMP could not be read. Nothing was stopped and nothing was dropped; the stack is still serving."
    ;;
esac

log "copying archive into the postgres container"
docker cp "$HOST_TMP" "${PG_CID}:${CONTAINER_TMP}"

# Validate BEFORE dropping anything. A corrupt archive discovered after the drop
# leaves the instance with no database at all.
docker exec -i "$PG_CID" pg_restore -l "$CONTAINER_TMP" > /dev/null \
  || die "archive is not a readable custom-format dump (or was written by a newer pg_dump than this server's pg_restore can read — see its message above) — nothing was dropped"

# --- schema preflight: can the PINNED images reach this dump's schema? ---------
# THE FAILURE THIS CLOSES (A38 rehearsal, 2026-09-07, run 13). Everything below
# this point is irreversible: the database is dropped, the archive is reloaded,
# and only THEN are the two migrators run — from the images pinned in $ENV_FILE.
# Exactly one pairing works, a dump whose schema the pinned migrator can reach,
# and nothing checked it. With the tags already rewritten to the previous
# release (which rollback.sh does before it fails), this script dropped the
# database, reloaded it successfully, and died at "running core migrations" —
# leaving the site dark, `verify-blobs` and `up -d` never run, and nothing in
# the output explaining any of it.
#
# The dump's ledger is read OUT OF THE ARCHIVE, with no temporary database:
# `pg_restore --data-only -t <ledger>` prints that table's COPY block straight
# from the custom-format dump. The IMAGE is asked what it embeds rather than a
# checkout being read, because migrations are compiled into the release binaries
# and what matters is what the container that runs after the drop can do.
#
# It runs after the archive has been validated and copied in (both needed) and
# before the drop, so a refusal here means NOTHING happened.

# dump_ledger_row <table> — prints "<version> <dirty>" for the first row of that
# ledger in the archive, or nothing at all when the dump does not carry it (a
# database the service has never migrated). Never fails the script: an
# unreadable ledger is reported as "not checked", never as "checked and fine".
dump_ledger_row() {
  local table="$1"
  docker exec -i "$PG_CID" pg_restore --data-only -t "$table" -f - "$CONTAINER_TMP" 2>/dev/null \
    | awk -v t="$table" 'index($0, "COPY ") == 1 && index($0, t) > 0 { getline; print $1, $2; exit }' \
    || true
}

# image_embedded_max <service> — the newest migration compiled into that
# service's PINNED image, or nothing when the image cannot answer. `run --rm
# --no-deps` starts no database: `migrate embedded-max` reads the embedded
# migrations and never opens a connection. The image is pulled here if it is not
# on the host yet, which is the same pull `run --rm migrate` does after the drop
# — better to discover an unreachable registry now than then.
image_embedded_max() {
  local svc="$1"
  "${COMPOSE[@]}" run --rm --no-deps "$svc" migrate embedded-max 2>/dev/null \
    | tr -d '\r' | grep -xE '[0-9]+' | tail -1 || true
}

# preflight_schema <label> <compose service> <ledger table> <tag key>
preflight_schema() {
  local what="$1" svc="$2" table="$3" tagkey="$4"
  local tag row version dirty embedded
  tag="$(env_get "$tagkey" '(unset)')"

  row="$(dump_ledger_row "$table")"
  if [ -z "$row" ]; then
    log "${what}: the dump carries no ${table} ledger, so there is nothing to compare (a database this service has never migrated)."
    return 0
  fi
  version="${row%% *}"
  dirty="${row##* }"
  case "$version" in
    ''|*[!0-9]*)
      log "${what}: could not read a version out of the dump's ${table} ledger (got '${row}'). NOT CHECKED — this is not a statement that the pairing is fine."
      return 0
      ;;
  esac
  version="$((10#$version))"

  # A dirty ledger in the dump fails in the same place and the same way as an
  # unreachable version: both migrators refuse it, AFTER the drop. Same gate,
  # same override.
  if [ "$dirty" = "t" ] || [ "$dirty" = "true" ]; then
    if [ "$ALLOW_SCHEMA_MISMATCH" -ne 1 ]; then
      die "${what}: the dump's ${table} ledger is DIRTY at version ${version} — a migration was half-applied when it was taken, and both migrators refuse a dirty ledger. They run AFTER this script has dropped and reloaded the database, so restoring would leave you with the site down and a database whose schema nobody can vouch for. Restore an earlier, clean dump instead; or, if you have already worked out what that migration did, restore with --allow-schema-mismatch and repair the ledger by hand afterwards (see 'Migration failed mid-deploy' in deploy/README.md). Nothing was changed."
    fi
    log "${what}: WARNING — the dump's ${table} ledger is DIRTY at version ${version}; continuing because --allow-schema-mismatch was passed. Expect the migrator step below to refuse it."
  fi

  embedded="$(image_embedded_max "$svc")"
  if [ -z "$embedded" ]; then
    log "${what}: the pinned image (${tagkey}=${tag}) does not answer 'migrate embedded-max', so the dump's schema ${version} could NOT be checked against it. Every release cut before that subcommand existed lands here. Continuing — but if the migrator step below refuses the restored database, this pairing is the first thing to look at."
    return 0
  fi
  embedded="$((10#$embedded))"

  if [ "$version" -gt "$embedded" ]; then
    if [ "$ALLOW_SCHEMA_MISMATCH" -ne 1 ]; then
      die "${what}: the dump is at ${version}; pinned ${tagkey}=${tag} carries up to ${embedded}. The migrator runs AFTER the drop and the reload, and it cannot walk a ledger that is ahead of it, so this restore would end with the database replaced, the site down, and no way back from this script's output — this is exactly A38 run 13. Set ${tagkey} in ${ENV_FILE} to the release that carries schema ${version} (the release this dump was taken on), or pass --allow-schema-mismatch if you know better. Nothing was changed."
    fi
    log "${what}: WARNING — the dump is at ${version} and pinned ${tagkey}=${tag} carries up to ${embedded}; continuing because --allow-schema-mismatch was passed."
    return 0
  fi

  if [ "$version" -lt "$embedded" ]; then
    log "${what}: dump schema ${version}, pinned ${tagkey}=${tag} carries up to ${embedded} — the migrator step below will apply the difference. This is the documented forward path."
    return 0
  fi
  log "${what}: dump schema ${version} matches what ${tagkey}=${tag} carries — nothing to apply."
}

log "checking that the pinned images can reach this dump's schema"
preflight_schema "core"   migrate        schema_migrations       VIDRA_CORE_TAG
preflight_schema "search" search-migrate vidra_search_migrations VIDRA_SEARCH_TAG

# --- reference IPFS node archive (IPFS_REFERENCE_ENABLED=true only) ------------
# Checked here, with the stack still serving, and put back just before `up -d`.
# Only a WARNING when missing or unusable: the node's repo has nothing to do
# with whether the database restore succeeds, so it may not stop it.
KUBO_RESTORE=0
if is_true "$(env_get IPFS_REFERENCE_ENABLED false)"; then
  if [ -z "$KUBO_ARCHIVE" ]; then
    case "$(basename "$DUMP")" in
      vidra-[0-9]*.dump.gz|vidra-[0-9]*.dump)
        KUBO_ARCHIVE="$(basename "$DUMP")"
        KUBO_ARCHIVE="$(dirname "$DUMP")/vidra-ipfs-reference-${KUBO_ARCHIVE#vidra-}"
        KUBO_ARCHIVE="${KUBO_ARCHIVE%.dump*}.tar.gz" ;;
    esac
  fi
  if [ -z "$KUBO_ARCHIVE" ] || [ ! -f "$KUBO_ARCHIVE" ]; then
    printf '[restore] WARNING: IPFS_REFERENCE_ENABLED=true but there is no reference node archive (%s). The node'"'"'s repo is NOT restored and keeps what its volume holds now; on a new host that is nothing, and the node starts with a NEW identity and no pins. The enroller that is meant to re-add pinned videos from the database ledger is not shipped yet, so nothing re-adds them today. Name an archive with --ipfs-reference-archive. Continuing with the database restore.\n' "${KUBO_ARCHIVE:-none derived from $(basename "$DUMP")}" >&2
  elif ! KUBO_MEMBERS="$(tar -tzf "$KUBO_ARCHIVE")" || ! grep -qx 'ipfs/config' <<<"$KUBO_MEMBERS"; then
    printf '[restore] WARNING: %s is unreadable or has no ipfs/config (the node identity), so the reference node repo is NOT restored and its volume is left as it is. Continuing with the database restore.\n' "$KUBO_ARCHIVE" >&2
  else
    KUBO_RESTORE=1
    log "reference node archive $(basename "$KUBO_ARCHIVE") will be restored before start-up"
    # A derived archive pairs with the dump by construction. One named by hand
    # may come from a different backup: the database's pin ledger then
    # describes one moment and the node's pins another, and nothing reconciles
    # them today. Warned, not refused — an older node repo can still be the
    # best one on hand, and it must not cost the database restore.
    if [ -n "$KUBO_ARCHIVE_NAMED" ]; then
      kubo_stamp_re='^[0-9]{8}T[0-9]{6}Z$'
      dump_stamp="$(basename "$DUMP")"; dump_stamp="${dump_stamp#vidra-}"; dump_stamp="${dump_stamp%%.dump*}"
      kubo_stamp="$(basename "$KUBO_ARCHIVE")"; kubo_stamp="${kubo_stamp#vidra-ipfs-reference-}"; kubo_stamp="${kubo_stamp%.tar.gz}"
      if ! [[ "$dump_stamp" =~ $kubo_stamp_re && "$kubo_stamp" =~ $kubo_stamp_re ]]; then
        printf '[restore] WARNING: the timestamp of %s cannot be matched to the dump %s (names other than vidra-<UTC>.dump.gz / vidra-ipfs-reference-<UTC>.tar.gz carry none), so it may come from a different backup: the database'"'"'s pin ledger and the node'"'"'s pins may disagree. Restoring it as asked.\n' "$(basename "$KUBO_ARCHIVE")" "$(basename "$DUMP")" >&2
      elif [ "$dump_stamp" != "$kubo_stamp" ]; then
        printf '[restore] WARNING: %s is from %s but the dump is from %s: the database'"'"'s pin ledger and the node'"'"'s pins may disagree. Restoring it as asked.\n' "$(basename "$KUBO_ARCHIVE")" "$kubo_stamp" "$dump_stamp" >&2
      fi
    fi
  fi
elif [ -n "$KUBO_ARCHIVE" ]; then
  # Ignoring it silently would let an operator believe the node was restored.
  printf '[restore] WARNING: --ipfs-reference-archive %s was given but IPFS_REFERENCE_ENABLED is not true in %s, so the reference node repo is NOT restored. Continuing with the database restore.\n' "$KUBO_ARCHIVE" "$ENV_FILE" >&2
fi

# --- stop everything holding a connection --------------------------------------
# api is the obvious one. search is the easy one to forget: it shares this exact
# database in the `search` schema, so leaving it up means it reconnects into a
# half-restored database and logs errors for the whole restore. frontend goes
# too, so nobody sees a site backed by a database mid-restore.
#
# THIS RUNS AFTER EVERY VALIDATION, and that ordering is the point (A37-3). It
# used to be the first thing the script did, so a corrupt archive or a refused
# schema pairing took the site down and THEN correctly refused to change
# anything: the refusal was right and the outage in front of it was pure loss.
# Everything above this line only reads — the archive is decompressed, copied in,
# proved to be a readable custom-format dump, and checked against what the pinned
# images can migrate — so a refusal now means the stack never stopped serving.
# Everything below it is irreversible.
log "stopping api, search and frontend"
"${COMPOSE[@]}" stop api search frontend

# --- drop + create -------------------------------------------------------------
# --force (PG13+) terminates remaining backends; there should be none left after
# the stop above, but a stray psql or a slow-draining connection would otherwise
# make dropdb fail. Connecting through the maintenance `postgres` database
# because you cannot drop the database you are connected to.
log "dropping and recreating '${PGDB}'"
docker exec -i "$PG_CID" dropdb -U "$PGUSER" --force --if-exists "$PGDB"
docker exec -i "$PG_CID" createdb -U "$PGUSER" -O "$PGUSER" "$PGDB"

# --- restore: everything but privileges, then the privileges -------------------
# THE FAILURE THIS CLOSES. Roles are cluster-wide and pg_dump does not carry
# them, but it does carry every GRANT made to them — e.g. to the IPFS reference
# reader that deploy/ipfs-reference/runtime/native/init-reader.py creates. On a
# fresh volume (a new host, the major-upgrade runbook) that role does not exist,
# each such GRANT fails, and pg_restore exits 1 after loading EVERYTHING else
# ("errors ignored on restore: N"). One exit status cannot tell that apart from
# a broken restore, so `set -e` ended the script here: database replaced,
# migrators never run, site down, and no line saying why.
#
# So the schema and data go first with --no-acl, gated by `set -e` exactly as
# before, and the archive's privileges are then replayed through psql, which
# runs each GRANT as its own statement. Not pg_restore for that pass: it sends
# one ACL entry as ONE query, so a GRANT to a missing role also discards the
# grants after it in that entry, to roles that DO exist (measured on PG16).
# Not --no-acl alone: that would silently drop every grant the dump carries.
# Not pre-creating the role: init-reader.py refuses a role it did not create
# with its escrowed password, so a placeholder would block re-provisioning it.
#
# ONE role is the exception, because a migration owns it, not an operator
# script: vidra-core 0203 creates the group role vidra_ipfs_reference_origin
# (NOLOGIN NOINHERIT, no password) and grants it what the reference origin
# reads. A dump at schema 203+ carries those grants but not the role, and the
# migrators are a no-op on a dump already at HEAD, so nothing downstream would
# ever put them back: the origin's login role would join a group that holds
# nothing and fail closed, with only the generic WARNING below to say why.
# So when the archive grants to that role and the cluster lacks it, it is
# created here exactly as 0203 creates it, before the privileges are replayed.
# An existing role of that name is left alone. If the restoring user may not
# create roles this only warns, as 0203 does, and the grants are then reported
# missing by the pass below.
#
# Exactly one error class is tolerated — `role "X" does not exist` — and it is
# named in a WARNING. Any other error, or psql failing outright, stops here
# with api, search and frontend still stopped.
#
# With ON_ERROR_STOP=0 psql exits 0 whatever failed, so its stderr is the ONLY
# detector, and it is read allow-list style: every non-empty line must be the
# tolerated message, or the restore stops. Never "grep for ERROR:" — on a
# server whose lc_messages is not English that word is translated, every
# failed GRANT would go unseen, and the restore would report success without
# its privileges. PGOPTIONS forces untranslated server messages so the one
# tolerated line can match at all; if it cannot be set (POSTGRES_USER is not a
# superuser) psql cannot connect, exits non-zero, and that stops here too.
# `-f -`, not plain stdin: only then does psql prefix each message with
# `psql:<stdin>:LINE:` (measured — piped stdin gets no prefix), which is what
# the allow-list anchors on.
log "restoring with ${JOBS} parallel jobs (privileges in a second pass)"
docker exec -i "$PG_CID" pg_restore -U "$PGUSER" -d "$PGDB" -j "$JOBS" --no-acl "$CONTAINER_TMP"

CONTAINER_ACL="${CONTAINER_TMP}.acl"
ORIGIN_GROUP_ROLE=vidra_ipfs_reference_origin
acl_toc="$(docker exec -i "$PG_CID" pg_restore -l "$CONTAINER_TMP")" \
  || die "could not list the archive's privileges after restoring its data. The database is reloaded WITHOUT its GRANTs; migrations have not run and api, search and frontend are stopped."
acl_toc="$(printf '%s\n' "$acl_toc" | grep -E '^[0-9]+; [0-9]+ [0-9]+ (ACL|DEFAULT ACL) ' || true)"
if [ -n "$acl_toc" ]; then
  log "restoring privileges"
  printf '%s\n' "$acl_toc" | docker exec -i "$PG_CID" sh -c 'cat > "$1"' sh "$CONTAINER_ACL"
  origin_grants="$(docker exec "$PG_CID" pg_restore -L "$CONTAINER_ACL" -f - "$CONTAINER_TMP" </dev/null \
    | grep -cE " TO ${ORIGIN_GROUP_ROLE}( WITH GRANT OPTION)?;\$" || true)"
  if [ "${origin_grants:-0}" -gt 0 ]; then
    log "the archive grants to ${ORIGIN_GROUP_ROLE}; making sure that group role exists"
    docker exec "$PG_CID" psql -X -q -v ON_ERROR_STOP=1 -U "$PGUSER" -d "$PGDB" -c "
DO \$restore\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${ORIGIN_GROUP_ROLE}') THEN
    BEGIN
      CREATE ROLE ${ORIGIN_GROUP_ROLE} NOLOGIN NOINHERIT;
    EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;
    END;
  END IF;
END
\$restore\$;" </dev/null >/dev/null \
      || printf '[restore] WARNING: could not create the group role %s (does POSTGRES_USER lack CREATEROLE?). Its grants will be reported missing below; create it NOLOGIN NOINHERIT and re-grant it (vidra-core docs/operations.md, \"Reference origin\").\n' "$ORIGIN_GROUP_ROLE" >&2
  fi
  acl_rc=0
  acl_err="$( { docker exec -i "$PG_CID" pg_restore -L "$CONTAINER_ACL" -f - "$CONTAINER_TMP" \
    | docker exec -i -e PGOPTIONS='-c lc_messages=C' "$PG_CID" \
        psql -X -q -v ON_ERROR_STOP=0 -U "$PGUSER" -d "$PGDB" -f - >/dev/null; } 2>&1 )" || acl_rc=$?
  acl_other="$(printf '%s\n' "$acl_err" | grep -v '^[[:space:]]*$' \
    | grep -vE '^psql:<stdin>:[0-9]+: ERROR:  role "[^"]+" does not exist$' || true)"
  if [ "$acl_rc" -ne 0 ] || [ -n "$acl_other" ]; then
    printf '%s\n' "$acl_err" >&2
    die "restoring the archive's privileges failed (exit ${acl_rc}; errors above). The schema and data ARE restored; some GRANTs may be missing. Migrations have not run and api, search and frontend are stopped — fix the cause, then re-run this restore."
  fi
  # "Missing as grantee OR grantor": a grant made BY a role arrives wrapped in
  # SET SESSION AUTHORIZATION <grantor>; if that role is missing the SET fails
  # with this same message and the GRANT then runs as ${PGUSER}, i.e. it IS
  # applied, with a different grantor. So the warning does not claim "skipped".
  acl_missing="$(printf '%s\n' "$acl_err" | sed -n 's/^psql:<stdin>:[0-9]*: ERROR:  role "\([^"]*\)" does not exist$/\1/p' | sort -u | tr '\n' ' ')"
  if [ -n "$acl_missing" ]; then
    printf '[restore] WARNING: the dump names roles (as grantee or grantor) that do not exist on this cluster: %s— grants TO them were not restored, and grants made BY them were applied with the restoring user as grantor; every other grant was restored as dumped. Roles are cluster-wide and pg_dump does not carry them. Continuing. For vidra_native_reference_reader, re-run init-reader.py once the stack is up (deploy/ipfs-reference/runtime/native/README.md); recreate any other role and re-grant it by hand.\n' "$acl_missing" >&2
  fi
fi

# --- confirm the schema version ------------------------------------------------
# The dump carries whatever schema version was current when it was taken. Running
# both migrators brings it to HEAD if the dump is older than the deployed code,
# and is a no-op otherwise. If a migrator reports "dirty", follow the
# "Migration failed mid-deploy" runbook section in deploy/README.md.
#
# Each call passes NO command: the compose `command:` is `migrate up` on that
# service's own release image, whose migrations are compiled in (no CLI
# container, no bind-mounted migrations directory). `set -e` is the gate — a
# non-zero exit from either migrator aborts before api/frontend are started.
log "running core migrations"
"${COMPOSE[@]}" run --rm migrate
log "running search migrations"
"${COMPOSE[@]}" run --rm search-migrate

# --- blob-reference consistency ------------------------------------------------
# The dump was taken at time T; the object store is whatever it is at T+n. The
# two are only a matched pair if they were captured together, and they usually
# are not: media is backed up by the provider's versioning (S3) or by a separate
# volume snapshot (local), on its own schedule. A video deleted after the dump
# comes back as a row with no object, and nothing else in the system notices —
# the api simply 404s that one video, forever, and an operator finds out from a
# viewer.
#
# `verify-blobs` asks the store about every object the restored database
# references. It only ever READS: no repair mode, no deletes.
#
# It runs on the **api** service, not the migrate one-shot: the migrator is given
# DATABASE_URL and nothing else, and this needs the whole STORAGE_* set to know
# which bucket or directory to ask. Same image, same env file, same compose
# chain as every other call in this script.
#
# The default emergency restore continues with a warning. Recovery acceptance
# opts into --require-media-consistent: missing or unverifiable bytes must keep
# apps stopped, rather than producing a successful rehearsal from a DB alone.
# `set -e` is deliberately suspended for the call
# (the `|| rc=$?` form) to distinguish the failure classes. Default-mode exits:
#   0  consistent
#   3  verified, and it is wrong  -> WARN and continue
#   1  could not verify at all    -> WARN and continue
# The two are kept apart on purpose: "the media is gone" and "I could not reach
# the bucket" send an operator to completely different places.
#
# The emergency default is a short existence pass; strict acceptance deliberately
# allows time for the full hash/dependency walk. Neither mode repairs anything.
log "verifying that the restored database's media is present"
verify_rc=0
if [ "$REQUIRE_MEDIA_CONSISTENT" -eq 1 ]; then
  verify_report="$("${COMPOSE[@]}" run --rm api verify-blobs --hash --deep --json "--timeout=$RESTORE_MEDIA_TIMEOUT")" || verify_rc=$?
  printf '%s\n' "$verify_report"
  if [ "$verify_rc" -eq 0 ]; then
    # Older images can return 0 after checking only a nonempty HLS directory.
    # Require the exact-dependency verifier's versioned machine contract too.
    python3 -c 'import json,sys
try:
    report=json.load(sys.stdin)
    valid=isinstance(report,dict) and type(report.get("deep_verification_version")) is int and report["deep_verification_version"]==1
except (ValueError,TypeError):
    valid=False
sys.exit(0 if valid else 1)' <<< "$verify_report" \
      || die "strict media verification requires a valid exact-dependency report (deep_verification_version=1); applications remain stopped"
  fi
else
  "${COMPOSE[@]}" run --rm api verify-blobs --timeout=10m || verify_rc=$?
fi
if [ "$REQUIRE_MEDIA_CONSISTENT" -eq 1 ] && [ "$verify_rc" -ne 0 ]; then
  die "strict media verification failed (verify-blobs exited $verify_rc); database restored, but api, search and frontend remain stopped. Preserve the findings and repair or recover the media before retrying acceptance."
fi
case "$verify_rc" in
  0)
    log "media consistency: every object the restored database references is present"
    ;;
  3)
    cat >&2 <<EOF
[restore] ================================ WARNING ================================
[restore] MEDIA REFERENCED BY THE RESTORED DATABASE IS NOT ALL PRESENT.
[restore]
[restore] The restore itself SUCCEEDED and is continuing. This is about the object
[restore] store, not the database: rows point at media the store does not have.
[restore]
[restore] The usual causes, in order of likelihood:
[restore]   * the dump is OLDER than the media store, and the missing objects were
[restore]     deleted after it was taken — in which case the rows are stale, not the
[restore]     media, and the affected videos were already gone before this restore;
[restore]   * the media was restored SEPARATELY from a different point in time (an
[restore]     S3 bucket restore, a media_data volume snapshot) and has not caught up;
[restore]   * STORAGE_* points at a different bucket or directory than the one this
[restore]     database was written against. Check that FIRST — it is the one cause
[restore]     that is a configuration mistake rather than a data fact.
[restore]
[restore] The key list above names what is missing. Nothing was changed: this check
[restore] only reads.
[restore]
[restore] Next: once the stack is up, re-run it with content hashes, which also
[restore] detects media that is present but CORRUPT (it reads the whole library, so
[restore] give it a real timeout):
[restore]
[restore]   ${COMPOSE[*]} run --rm api verify-blobs --hash --deep --timeout=4h
[restore]
[restore] See "Backups & restore" in deploy/README.md and "Verifying media
[restore] consistency" in vidra-core/docs/operations.md.
[restore] =========================================================================
EOF
    ;;
  *)
    cat >&2 <<EOF
[restore] ================================ WARNING ================================
[restore] MEDIA CONSISTENCY COULD NOT BE VERIFIED (verify-blobs exited ${verify_rc}).
[restore]
[restore] The restore itself SUCCEEDED and is continuing. This is NOT a finding
[restore] about your media — it means the check could not be made at all: the
[restore] object store or the database was unreachable, the STORAGE_* configuration
[restore] is unusable, or the run timed out. The output above says which.
[restore]
[restore] Do not read this as "the media is fine". Re-run it by hand once the stack
[restore] is up:
[restore]
[restore]   ${COMPOSE[*]} run --rm api verify-blobs
[restore]
[restore] An image older than the release that added the subcommand refuses it as an
[restore] unknown subcommand and exits 1, which also lands here.
[restore]
[restore] See "Backups & restore" in deploy/README.md and "Verifying media
[restore] consistency" in vidra-core/docs/operations.md.
[restore] =========================================================================
EOF
    ;;
esac

# --- reference IPFS node repo ------------------------------------------------
# The node is stopped and its volume REPLACED by the archive, through a
# throwaway container of the node's own image (create makes the container and
# volume on a new host). Every step here is guarded, the stop included: this
# runs AFTER the database was reloaded, so a bare failing call would end the
# run under errexit with the site never started. A failure warns and the site
# still comes up.
#
# The archive is extracted into a staging directory INSIDE the volume (so
# every move below is a rename on one filesystem, never a second full copy)
# and checked for ipfs/config before anything in the live repo is touched:
# wiping first meant a truncated archive left the volume empty and the node
# started with a fresh identity, with only a tar error to say so.
#
# The swap then RENAMES, never deletes, until the new repo is verified in
# place, so whatever stops it — an error, a signal, SIGKILL, the container
# being killed — one complete repo is always on the volume (a power cut is
# not covered: nothing here fsyncs the renames):
#   1. move the old entries aside into .vidra-old (staging holds the whole
#      new repo throughout);
#   2. rename staging to .vidra-new, marking that step 1 completed, then move
#      the new entries in (.vidra-old holds the whole old repo throughout);
#   3. verify .vidra-new emptied and config is in place; only then remove
#      .vidra-old.
# Every move is checked AFTERWARDS, because `find -exec mv {} … ";"` exits 0
# even when mv fails: the leftover check after step 1 and the rmdir after
# step 2 are what turn a partial move into a failure. The EXIT trap removes
# staging only until step 1 starts (it is the new repo's only copy after
# that); a trap does not run on SIGKILL, which is why correctness rests on the
# ordering, not on the trap. Which .vidra-* dirs are left says exactly where a
# swap stopped, and the next run REFUSES to start while .vidra-old or
# .vidra-new exists rather than guess; deploy/README.md ("Restoring the
# reference IPFS node") gives the commands for each case.
#
# Every path in the script is a literal: its rm -rf runs over the node's
# identity, and a variable that expanded empty or wrong would aim it
# elsewhere. Single quotes keep this shell from expanding anything in it.
# tests/restore_ipfs_reference_test.py asserts deploy/README.md carries this
# exact text as the hand-repair command.
KUBO_EXTRACT='set -e
if [ -e /data/ipfs/.vidra-old ] || [ -e /data/ipfs/.vidra-new ]; then
  echo "refusing: /data/ipfs/.vidra-old or /data/ipfs/.vidra-new exists, so an earlier restore stopped mid-swap and one of them may hold the only complete repo. Nothing was changed. Follow Restoring the reference IPFS node in deploy/README.md." >&2
  exit 1
fi
trap "rm -rf /data/ipfs/.vidra-restore" EXIT
rm -rf /data/ipfs/.vidra-restore
mkdir /data/ipfs/.vidra-restore
tar -xzf - -C /data/ipfs/.vidra-restore
test -f /data/ipfs/.vidra-restore/ipfs/config
trap - EXIT
mkdir /data/ipfs/.vidra-old
find /data/ipfs -mindepth 1 -maxdepth 1 ! -name ".vidra-*" -exec mv {} /data/ipfs/.vidra-old/ ";"
if find /data/ipfs -mindepth 1 -maxdepth 1 ! -name ".vidra-*" | grep -q .; then
  echo "could not move the old repo aside; the new one is intact in /data/ipfs/.vidra-restore/ipfs. See deploy/README.md." >&2
  exit 1
fi
mv /data/ipfs/.vidra-restore /data/ipfs/.vidra-new
find /data/ipfs/.vidra-new/ipfs -mindepth 1 -maxdepth 1 -exec mv {} /data/ipfs/ ";"
if ! rmdir /data/ipfs/.vidra-new/ipfs /data/ipfs/.vidra-new || ! test -f /data/ipfs/config; then
  echo "could not move the new repo into place; the old one is intact in /data/ipfs/.vidra-old. See deploy/README.md." >&2
  exit 1
fi
rm -rf /data/ipfs/.vidra-old'
if [ "$KUBO_RESTORE" -eq 1 ]; then
  log "restoring the reference IPFS node repo from $(basename "$KUBO_ARCHIVE")"
  if ! "${COMPOSE[@]}" stop ipfs-reference-kubo; then
    KUBO_RESTORE=0
    printf '[restore] WARNING: could not stop ipfs-reference-kubo (output above), so its repo was NOT replaced: the node keeps the volume it had. The site is started regardless. Do NOT re-run this script for it (that restores the database again); follow "Restoring the reference IPFS node" in deploy/README.md with %s.\n' "$KUBO_ARCHIVE" >&2
  elif "${COMPOSE[@]}" create ipfs-reference-kubo \
    && KUBO_CID="$("${COMPOSE[@]}" ps -a -q ipfs-reference-kubo)" && [ -n "$KUBO_CID" ] \
    && KUBO_IMAGE="$(docker inspect -f '{{.Image}}' "$KUBO_CID")" \
    && docker run --rm -i --network none --user 1000:100 --volumes-from "$KUBO_CID" \
      --entrypoint sh "$KUBO_IMAGE" -c "$KUBO_EXTRACT" < "$KUBO_ARCHIVE"; then
    log "reference node repo restored"
  else
    KUBO_RESTORE=0
    printf '[restore] WARNING: restoring the reference node repo FAILED (output above); ipfs-reference-kubo stays stopped. A failed extract or check leaves its volume as it was; a failure during the swap leaves one complete repo in it plus .vidra-* dirs that say where it stopped. Do NOT re-run this script for it (that restores the database again); follow "Restoring the reference IPFS node" in deploy/README.md with %s.\n' "$KUBO_ARCHIVE" >&2
  fi
fi

# --- back up ---------------------------------------------------------------
log "starting api, search and frontend"
"${COMPOSE[@]}" up -d --no-build api search frontend
if [ "$KUBO_RESTORE" -eq 1 ]; then
  "${COMPOSE[@]}" up -d --no-build ipfs-reference-kubo \
    || printf '[restore] WARNING: ipfs-reference-kubo did not start (output above); the site is unaffected.\n' >&2
fi

log "waiting up to ${READY_TIMEOUT}s for http://127.0.0.1:${HTTP_PORT}/readyz"
deadline=$(( $(date +%s) + READY_TIMEOUT ))
until curl -fsS -m 5 -o /dev/null "http://127.0.0.1:${HTTP_PORT}/readyz"; do
  [ "$(date +%s)" -lt "$deadline" ] || die "api did not become ready within ${READY_TIMEOUT}s — check: ${COMPOSE[*]} logs api"
  sleep 3
done

log "restore complete; /readyz is 200"
