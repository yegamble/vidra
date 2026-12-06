#!/usr/bin/env bash
#
# Nightly PostgreSQL + configuration backup for a single-host Vidra deployment.
#
#   ./deploy/backup.sh
#   ENV_FILE=env/staging.env ./deploy/backup.sh
#
# Produces TWO files per run, sharing one UTC stamp:
#
#   backups/vidra-<stamp>.dump.gz          the database, custom-format (-Fc),
#                                          which is what pg_restore's parallel
#                                          (-j) restore requires; a plain SQL
#                                          dump cannot be restored in parallel
#                                          and takes far longer on real data.
#   backups/vidra-config-<stamp>.tar.gz    $ENV_FILE + deploy/Caddyfile.local,
#                                          stored repo-relative so recovery is
#                                          `tar -xzf … -C /opt/vidra`.
#
# plus, only with IPFS_REFERENCE_ENABLED=true, a THIRD file: the reference IPFS
# node's repo, backups/vidra-ipfs-reference-<stamp>.tar.gz (see its block below).
#
# ONE dump covers BOTH services: vidra-search shares the core database and lives
# in its own `search` schema, so a database-wide pg_dump already contains it.
# Redis is deliberately NOT backed up — it holds only cache, rate-limit counters
# and dedup keys, and may be flushed at any time.
#
# What this script does NOT back up: media. With STORAGE_BACKEND=s3 use the
# object store's own versioning/replication; with `local`, snapshot the
# media_data volume on the same cadence so DB rows and files stay consistent —
# see "Local media volume snapshots" in deploy/README.md for the one-liner.
#
# Because the media is captured on its own schedule, the dump and the store are
# NOT a matched pair: this dump is a snapshot at T and the bucket is whatever it
# is at T+n. Two things close that loop rather than a knob here — the media-GC
# safety rails (which refuse to delete from a store this install has not been
# shown to own, and refuse a sweep that finds an implausible share to be
# garbage), and `verify-blobs`, which deploy/restore.sh runs automatically after
# a restore to name every row whose object is not there. Read "S3-canonical
# deployments" in deploy/README.md before choosing a bucket's durability
# settings: versioning without a non-current-version expiry rule is the trap
# that quietly doubles a media bill forever.
#
# Safe to re-run at any time, and safe to run while the stack is serving traffic
# (pg_dump takes a consistent MVCC snapshot; it does not lock writers out).
#
# Optional off-site copy and dead-man's-switch ping are both opt-in and are
# skipped silently-but-loudly (a log line) when unconfigured — see the
# BACKUP_RCLONE_REMOTE / BACKUP_S3_URI / HEALTHCHECKS_URL blocks below.
# BACKUP_AGE_RECIPIENTS (age public keys) encrypts the off-site copies
# client-side. Without it, or an rclone `crypt` remote, or an explicit
# BACKUP_OFFSITE_PLAINTEXT=true, the CONFIG archive is refused off-site (the dump
# still goes) and the run exits non-zero — see "Plaintext refusal" below.

set -euo pipefail

# Database dumps contain private account data just like the config archive.
# Restrict creation, including .part and decompressed verification files: chmod
# after writing would leave those bytes readable during the backup itself.
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

ENV_FILE="${ENV_FILE:-env/production.env}"
BACKUP_DIR="${BACKUP_DIR:-$REPO_ROOT/backups}"
# Retention. "14 daily + 8 weekly" as documented in deploy/README.md: every dump
# taken on the 14 most recent days that have a dump, plus the newest dump in each
# of the 8 most recent 7-day buckets.
KEEP_DAILY="${KEEP_DAILY:-14}"
KEEP_WEEKLY="${KEEP_WEEKLY:-8}"

log()  { printf '[backup] %s\n' "$*"; }
die()  { printf '[backup] ERROR: %s\n' "$*" >&2; exit 1; }

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (cp env/production.env.example env/production.env)"

# env_get, is_true and the compose chain live in deploy/lib.sh — every script
# that addresses the running stack must assemble the SAME project. Sourced here,
# after log/die and ENV_FILE, which is the contract lib.sh documents.
# shellcheck source=deploy/lib.sh
. "$REPO_ROOT/deploy/lib.sh"
vidra_maintenance_lock "$REPO_ROOT"

PGUSER="$(env_get POSTGRES_USER vidra)"
PGDB="$(env_get POSTGRES_DB vidra)"

# Sets COMPOSE, EXTERNAL_POSTGRES and EXTERNAL_REDIS.
vidra_compose_chain warn

# These knobs are documented in production.env, but used to be read only from
# the process environment: a correctly configured timer could report success
# while keeping every recovery artifact on the host it was meant to protect.
# Do not source the secrets file. An explicitly empty process value still
# disables a file setting for a one-off local-only run.
# Did the PROCESS set a target at all (empty counts)? Recorded before the
# assignments below make both "set": an exported EMPTY BACKUP_RCLONE_REMOTE= or
# BACKUP_S3_URI= is the operator's deliberate "local only, this run" signal, and
# the host check in the off-site block must honour it.
TARGET_EXPORTED=""
for _k in BACKUP_RCLONE_REMOTE BACKUP_S3_URI; do
  # Captured, not `env | grep -q`: -q can SIGPIPE env, which pipefail reports as failure.
  if [ -n "$(env | grep "^${_k}=" || true)" ]; then TARGET_EXPORTED=1; fi
done
BACKUP_RCLONE_REMOTE="${BACKUP_RCLONE_REMOTE-$(env_get BACKUP_RCLONE_REMOTE '')}"
BACKUP_S3_URI="${BACKUP_S3_URI-$(env_get BACKUP_S3_URI '')}"
BACKUP_S3_ENDPOINT="${BACKUP_S3_ENDPOINT-$(env_get BACKUP_S3_ENDPOINT '')}"
BACKUP_AGE_RECIPIENTS="${BACKUP_AGE_RECIPIENTS-$(env_get BACKUP_AGE_RECIPIENTS '')}"
BACKUP_OFFSITE_PLAINTEXT="${BACKUP_OFFSITE_PLAINTEXT-$(env_get BACKUP_OFFSITE_PLAINTEXT '')}"
HEALTHCHECKS_URL="${HEALTHCHECKS_URL-$(env_get HEALTHCHECKS_URL '')}"
BACKUP_REQUIRE_OFFSITE="${BACKUP_REQUIRE_OFFSITE-$(env_get BACKUP_REQUIRE_OFFSITE '')}"

# --- does THIS host expect an off-site copy? ----------------------------------------
# On a real host the off-site remote lives in /etc/vidra/backup.env, loaded by
# a systemd EnvironmentFile (if the unit is wired to it) and NOT by an operator's shell. A hand-run ./deploy/backup.sh
# in a maintenance window used to see no remote, log LOCAL COPY ONLY, write
# last_success and exit 0 — the only copy stayed on the box it was meant to
# protect. This script never LOADS that file (it also carries RCLONE_CONFIG /
# AWS_* which a hand run cannot reproduce, so using just the remote name would
# upload with the wrong client config); it only asks whether the file NAMES a
# target, and if so refuses to call a local-only run a success. Presence check
# only: the value is never used or printed.
#
# Never under systemd (INVOCATION_ID): the nightly run behaves exactly as it
# always did. Unknown (file unreadable, directory not traversable, not a regular
# file) counts as yes: guessing "local-only" there is the original silent loss.
# BACKUP_HOST_ENV_FILE is the test override; empty or /dev/null means no file.
BACKUP_HOST_ENV_FILE="${BACKUP_HOST_ENV_FILE-/etc/vidra/backup.env}"
host_file_names_target() {
  local f="$BACKUP_HOST_ENV_FILE" k val
  case "$f" in ''|/dev/null) return 1 ;; esac
  if [ ! -e "$f" ]; then
    # Absent is only knowable when the directory can be searched; otherwise
    # [ -e ] is false for a file we simply cannot see.
    if [ -d "$(dirname "$f")" ] && [ ! -x "$(dirname "$f")" ]; then return 0; fi
    return 1
  fi
  { [ -f "$f" ] && [ -r "$f" ]; } || return 0
  for k in BACKUP_RCLONE_REMOTE BACKUP_S3_URI; do
    val="$(sed -n "s/^[[:space:]]*${k}[[:space:]]*=[[:space:]]*//p" "$f" | tail -n1 | tr -d '\r')"
    case "$val" in
      \"*\") val="${val%\"}"; val="${val#\"}" ;;
      \'*\') val="${val%\'}"; val="${val#\'}" ;;
    esac
    [ -z "$val" ] || return 0
  done
  return 1
}

# BACKUP_REQUIRE_OFFSITE=true: a run with no off-site target is a FAILURE, not
# LOCAL COPY ONLY (see the off-site block). Opt-in, so local-only hosts are
# unchanged; set it in /etc/vidra/backup.env on a host that must never be so.

# This script dumps by `docker exec`-ing pg_dump inside the BUNDLED postgres
# container. With VIDRA_EXTERNAL_POSTGRES=true there is no such container, so
# refuse in one sentence rather than fail at `ps -q postgres` with a message
# about a stack that is not running.
#
# Deliberately placed BEFORE the healthchecks.io trap and the /start ping: a
# refusal is not a backup attempt, so the dead-man's switch stays silent and
# the "no ping since <t>" alert fires — which is the correct signal, because
# this host is genuinely taking no backups from here.
if [ "$EXTERNAL_POSTGRES" -eq 1 ]; then
  die "VIDRA_EXTERNAL_POSTGRES=true in $ENV_FILE — external Postgres: use your provider's backup/restore (automated backups + point-in-time recovery), and point HEALTHCHECKS_URL at that schedule instead of this script. Backing up a managed database is deliberately not reimplemented here. Nothing was written."
fi

# Dead-man's switch. A backup that never runs is the failure mode monitoring
# usually misses, so the ping is what alerts — not the script. Configure
# HEALTHCHECKS_URL=https://hc-ping.com/<uuid> (healthchecks.io, Better Stack,
# anything with the same /start + /fail convention).
HC_URL="${HEALTHCHECKS_URL:-}"
hc_ping() {
  [ -n "$HC_URL" ] || return 0
  curl -fsS -m 10 --retry 3 -o /dev/null "${HC_URL}${1:-}" || true
}
# Fires on ANY non-zero exit below, including a failed pg_dump or a failed
# integrity check, so a broken backup pages instead of silently succeeding.
# Written as an explicit `if` rather than `[ ... ] && hc_ping /fail`: a
# short-circuited AND-list is itself a failing command, and how `set -e` treats
# that inside a trap body varies between shell versions.
# The same trap removes the off-site ciphertext staging dir (ENC_DIR, set below
# only when BACKUP_AGE_RECIPIENTS is in use): a failed upload must not leave
# stray copies of every backup behind in BACKUP_DIR.
#
# It also unpauses the reference IPFS node (KUBO_PAUSED, set only while its
# repo is being archived): a paused node freezes every /ipfs/* response, so no
# exit path may leave it paused; nor may a half-written copy of its key
# (KUBO_TMP) outlive the run.
#
# The signal traps below are what make a signalled run REPORT failure. Without
# them bash does still run this EXIT trap when SIGHUP/SIGINT/SIGTERM kills it,
# but `$?` there is a stale 0 from the last command, so the run skipped the
# /fail ping and exited 0. With them, `exit 129/130/143` hands the trap a
# failing status, so a signalled run pings /fail and exits 128+N on every
# instance, IPFS reference profile on or off. SIGKILL cannot be trapped at all:
# a node paused when one lands stays paused, which is why the archive step
# below first unpauses a node an earlier run left paused.
#
# The trap body ignores further HUP/INT/TERM straight after reading `$?` (any
# earlier statement would overwrite it), so a second Ctrl-C or a systemd stop
# repeated while cleanup runs cannot cut the unpause short.
kubo_unpause() {
  [ -n "${KUBO_PAUSED:-}" ] || return 0
  local cid="$KUBO_PAUSED"
  KUBO_PAUSED=""
  docker unpause "$cid" >/dev/null && return 0
  printf '[backup] ERROR: could not unpause ipfs-reference-kubo (%s); /ipfs/* is frozen until you run: docker unpause %s\n' "$cid" "$cid" >&2
  return 1
}
# shellcheck disable=SC2154  # rc IS assigned — by the first statement of this very trap body.
trap 'rc=$?; trap "" HUP INT TERM; kubo_unpause || rc=1; [ -z "${KUBO_TMP:-}" ] || rm -f "$KUBO_TMP"; [ -z "${ENC_DIR:-}" ] || rm -rf "$ENC_DIR"; if [ "$rc" -ne 0 ]; then hc_ping /fail; fi; exit "$rc"' EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM

hc_ping /start

mkdir -p "$BACKUP_DIR"

PG_CID="$("${COMPOSE[@]}" ps -q postgres || true)"
[ -n "$PG_CID" ] || die "the postgres service is not running (start the stack first, or check ENV_FILE=$ENV_FILE)"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$BACKUP_DIR/vidra-${STAMP}.dump.gz"
TMP="${OUT}.part"

log "dumping database '${PGDB}' as '${PGUSER}' from container ${PG_CID:0:12}"
# Written to .part first and renamed only after the integrity check passes, so a
# half-written file can never be mistaken for a good backup by restore.sh or by
# the retention pass below. `set -o pipefail` makes a pg_dump failure fail the
# whole pipeline even though gzip would exit 0.
docker exec -i "$PG_CID" pg_dump -U "$PGUSER" -Fc "$PGDB" | gzip -c > "$TMP"

# Integrity check: pg_restore -l parses the archive's table of contents. It
# catches truncation and corruption for the price of a few hundred milliseconds,
# and it is the difference between "we have 8 weeks of backups" and "we have 8
# weeks of unusable files". Reuses the container's pg_restore so the client
# version always matches the server.
#
# NOT piped into pg_restore, deliberately. `pg_restore -l` reads only the
# archive's table of contents and then exits, closing its stdin. Whatever is
# still streaming into it takes SIGPIPE and exits 141, and `set -o pipefail`
# turns that into a failed pipeline — so a PERFECTLY GOOD archive is reported
# corrupt and deleted.
#
# That failure is size-dependent, which is what makes it vicious: while the
# database is small the writer finishes before the reader exits and the check
# passes, so it looks correct for as long as there is nothing worth backing up.
# It starts failing silently at exactly the point the backups begin to matter.
# Observed in production: every nightly dump discarded, and deploy.sh refusing
# to deploy because its pre-deploy dump "failed" — on archives that restored
# fine by hand.
#
# Decompressing to a file first removes the pipe, and with it the whole class.
log "verifying archive"
VERIFY_TMP="${TMP}.verify"
gzip -dc "$TMP" > "$VERIFY_TMP" || die "could not decompress $TMP for verification"
docker exec -i "$PG_CID" pg_restore -l < "$VERIFY_TMP" > /dev/null \
  || { rm -f "$VERIFY_TMP"; die "archive failed pg_restore -l — NOT keeping $TMP"; }
rm -f "$VERIFY_TMP"

mv "$TMP" "$OUT"
SIZE="$(du -h "$OUT" | cut -f1)"
log "wrote $OUT ($SIZE)"

# --- configuration archive -----------------------------------------------------
# The dump is only half a recovery. Restoring it needs the env file — every
# secret, every image tag, and MFA_KEY_KEK, which is the key-encryption key for
# stored TOTP secrets and is generated once and never derivable again — plus
# deploy/Caddyfile.local, which `vidra setup` generates and .gitignore keeps out
# of the repo on purpose. Before this, an off-site bucket full of dumps survived
# the host and the configuration needed to read them did not: a rebuild meant
# re-running setup, minting a NEW MFA_KEY_KEK, and discovering that every
# restored user's second factor was undecryptable.
#
# Members are stored RELATIVE TO THE REPO ROOT so recovery is one command with no
# path surgery — `tar -xzf backups/vidra-config-<stamp>.tar.gz -C /opt/vidra`
# lands env/production.env and deploy/Caddyfile.local exactly where the compose
# chain looks for them.
#
# Same STAMP as the dump, deliberately: the pair is one point in time, they
# retain into the same daily/weekly buckets, and an operator matching a config
# archive to a dump does it by reading, not by guessing at mtimes.
CONFIG_OUT="$BACKUP_DIR/vidra-config-${STAMP}.tar.gz"
CONFIG_MEMBERS=()
CONFIG_MISSING=()

# The env file may be given as an absolute path. tar members have to be
# repo-relative for the extract command above to be true, so an env file outside
# the checkout is named as UNCOVERED rather than silently stored under a path
# that would extract to the wrong place.
if [ -f "$REPO_ROOT/$ENV_FILE" ]; then
  CONFIG_MEMBERS+=("$ENV_FILE")
elif [ "${ENV_FILE#"$REPO_ROOT"/}" != "$ENV_FILE" ]; then
  CONFIG_MEMBERS+=("${ENV_FILE#"$REPO_ROOT"/}")
else
  CONFIG_MISSING+=("$ENV_FILE (outside $REPO_ROOT — cannot be stored repo-relative)")
fi

if [ -f "$REPO_ROOT/env/atproto-pds.env" ]; then
  CONFIG_MEMBERS+=(env/atproto-pds.env)
fi

if [ -f "$REPO_ROOT/deploy/Caddyfile.local" ]; then
  CONFIG_MEMBERS+=(deploy/Caddyfile.local)
else
  CONFIG_MISSING+=("deploy/Caddyfile.local (not generated yet — run 'vidra setup')")
fi

if [ ${#CONFIG_MEMBERS[@]} -eq 0 ]; then
  log "WARNING: no configuration file could be archived: ${CONFIG_MISSING[*]}"
  CONFIG_OUT=""
else
  if [ ${#CONFIG_MISSING[@]} -gt 0 ]; then
    log "WARNING: config archive is INCOMPLETE, missing: ${CONFIG_MISSING[*]}"
  fi
  CONFIG_TMP="${CONFIG_OUT}.part"
  # `umask 077` around the create, not chmod afterwards: this archive contains
  # JWT_SECRET and MFA_KEY_KEK in plaintext, and a chmod leaves a window in which
  # every account on the host can read them. The .part + verify + rename dance is
  # the dump's, for the dump's reason — a half-written archive must never be
  # mistaken for a usable one.
  ( umask 077; tar -czf "$CONFIG_TMP" -C "$REPO_ROOT" "${CONFIG_MEMBERS[@]}" )
  tar -tzf "$CONFIG_TMP" > /dev/null \
    || die "config archive failed tar -tzf — NOT keeping $CONFIG_TMP"
  chmod 600 "$CONFIG_TMP"
  mv "$CONFIG_TMP" "$CONFIG_OUT"
  log "wrote $CONFIG_OUT ($(du -h "$CONFIG_OUT" | cut -f1)): ${CONFIG_MEMBERS[*]}"
fi

# --- reference IPFS node repo (IPFS_REFERENCE_ENABLED=true only) ---------------
# The ipfs_reference_repo volume holds the node's config, which carries its
# PRIVATE identity key, and its datastore (pins and block references). Lose it
# and the node comes back as a different peer with nothing pinned. Archived
# with the node PAUSED, so the datastore is captured at one instant instead of
# mid-write; /ipfs/* responses stall for the few seconds that takes, and
# kubo_unpause (also in the EXIT trap) ends the pause on every path.
#
# Read through a throwaway container of the node's own image, which is
# already on the host: `docker exec` refuses a paused container. A failure
# here is recorded and raised after retention, like NO_OFFSITE_FAIL: it must
# not cost the database dump its off-site copy.
#
# The copy is bounded by BACKUP_IPFS_REFERENCE_TIMEOUT seconds (default 600),
# because every second it runs is a second /ipfs/* is frozen: a hung volume or
# a stuck daemon must not hold the node paused until someone notices. A
# timeout is an ordinary copy failure: unpause, discard the partial archive,
# fail the run. `--foreground` keeps the docker client in this script's
# process group, so a signal sent to the run still reaches it; the daemon
# removes the --rm container once its client is gone.
#
# That holds for a signal sent to the whole group: Ctrl-C, or `systemctl stop`
# (which signals every process in the unit's cgroup). A signal delivered ONLY
# to this bash process (`kill <pid>`) is different: bash runs a trap only once
# the foreground pipeline it is waiting on has finished, so the copy keeps
# going and the EXIT trap's unpause waits for it — up to
# BACKUP_IPFS_REFERENCE_TIMEOUT seconds, after which timeout(1) ends the copy
# and the trap unpauses the node. To stop a run promptly, signal its process
# group, not its pid.
#
# A run killed by SIGKILL (which no trap sees) leaves its .part behind. That
# file holds the node's private identity key and matches no prune pattern, so
# it would sit in backups/ indefinitely and travel with every copy of the
# directory. Every leftover is removed here, before this run writes its own,
# whatever the flag says now — an operator who turned the profile off after
# such a run still has the key on disk.
#
# Another LIVE run's file is ruled out only in the default layout:
# vidra_maintenance_lock serialises runs through the lock under this tree's
# backups/, so it does not cover a BACKUP_DIR shared by two trees, nor a tree
# too old to carry the lock helper. There, a concurrent run can lose its
# .part to this line. That run then fails LOUDLY — its archive check finds no
# file, so it reports the node archive as NOT backed up and withholds
# last_success — and its database dump is untouched. Deliberately not
# narrowed to "older than the copy timeout": a concurrent run's timeout is not
# knowable from here, and the key lying on disk is the worse failure.
rm -f -- "$BACKUP_DIR"/vidra-ipfs-reference-*.tar.gz.part
KUBO_OUT=""
KUBO_FAIL=""
if is_true "$(env_get IPFS_REFERENCE_ENABLED false)"; then
  KUBO_TIMEOUT="${BACKUP_IPFS_REFERENCE_TIMEOUT-$(env_get BACKUP_IPFS_REFERENCE_TIMEOUT 600)}"
  KUBO_CID="$("${COMPOSE[@]}" ps -q ipfs-reference-kubo || true)"
  KUBO_TMP="$BACKUP_DIR/vidra-ipfs-reference-${STAMP}.tar.gz.part"
  KUBO_STATE=""
  if ! [[ "$KUBO_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
    KUBO_FAIL="BACKUP_IPFS_REFERENCE_TIMEOUT='$KUBO_TIMEOUT' is not a whole number of seconds; the node was not paused and its repo was NOT backed up."
  elif [ -z "$KUBO_CID" ]; then
    KUBO_FAIL="IPFS_REFERENCE_ENABLED=true but ipfs-reference-kubo is not running, so its repo (the node identity and pins) was NOT backed up. Start it (./deploy/deploy.sh) and re-run."
  elif ! KUBO_STATE="$(docker inspect -f '{{.Image}} {{.State.Paused}}' "$KUBO_CID")"; then
    KUBO_FAIL="could not inspect ipfs-reference-kubo; its repo was NOT backed up."
  fi
  KUBO_IMAGE="${KUBO_STATE%% *}"
  # A run killed by SIGKILL (which no trap sees) while the node was paused
  # leaves it paused. `docker pause` on a paused container fails, so without
  # this every later run would fail the same way and /ipfs/* would stay frozen.
  if [ -z "$KUBO_FAIL" ] && [ "${KUBO_STATE##* }" = "true" ]; then
    log "ipfs-reference-kubo ${KUBO_CID:0:12} was left paused by an earlier run; unpausing it"
    docker unpause "$KUBO_CID" >/dev/null \
      || KUBO_FAIL="ipfs-reference-kubo was left paused by an earlier run and could not be unpaused; /ipfs/* is frozen until you run: docker unpause $KUBO_CID"
  fi
  if [ -z "$KUBO_FAIL" ]; then
    log "pausing ipfs-reference-kubo ${KUBO_CID:0:12} to archive its repo (at most ${KUBO_TIMEOUT}s)"
    # Set BEFORE the pause, so a signal that lands right after it still unpauses.
    KUBO_PAUSED="$KUBO_CID"
    kubo_rc=0
    if ! docker pause "$KUBO_CID" >/dev/null; then
      KUBO_PAUSED=""
      KUBO_FAIL="could not pause ipfs-reference-kubo; its repo was NOT backed up."
    else
      timeout --foreground -k 10 "$KUBO_TIMEOUT" \
        docker run --rm --network none --user 1000:100 --volumes-from "${KUBO_CID}:ro" \
        --entrypoint tar "$KUBO_IMAGE" -C /data -cf - ipfs | gzip -c > "$KUBO_TMP" || kubo_rc=$?
      # 124 is timeout(1)'s own "the deadline passed" status.
      if [ "$kubo_rc" -eq 124 ]; then
        KUBO_FAIL="archiving the ipfs-reference-kubo repo timed out after ${KUBO_TIMEOUT}s (BACKUP_IPFS_REFERENCE_TIMEOUT); it was NOT backed up."
      elif [ "$kubo_rc" -ne 0 ]; then
        KUBO_FAIL="archiving the ipfs-reference-kubo repo failed (exit $kubo_rc, output above); it was NOT backed up."
      fi
    fi
    kubo_unpause || KUBO_FAIL="${KUBO_FAIL:-the repo was archived but} ipfs-reference-kubo could not be unpaused (see above)."
    if [ -z "$KUBO_FAIL" ]; then
      # Without config (the identity) the archive cannot bring the node back.
      if KUBO_MEMBERS="$(tar -tzf "$KUBO_TMP")" && grep -qx 'ipfs/config' <<<"$KUBO_MEMBERS"; then
        # Guarded, not bare: under errexit a failed rename (full or read-only
        # disk, a permissions change on backups/) would end the run HERE, before
        # the database dump's off-site copy below. It is a node failure like the
        # others: recorded, raised after retention. The .part is removed below.
        if mv "$KUBO_TMP" "${KUBO_TMP%.part}"; then
          KUBO_OUT="${KUBO_TMP%.part}"
          log "wrote $KUBO_OUT ($(du -h "$KUBO_OUT" | cut -f1)): holds the node's private identity key"
        else
          KUBO_FAIL="the ipfs-reference-kubo archive could not be renamed into place (output above); it was NOT backed up."
        fi
      else
        KUBO_FAIL="the ipfs-reference-kubo archive is unreadable or has no ipfs/config; NOT keeping it."
      fi
    fi
  fi
  rm -f "$KUBO_TMP"
fi

# --- optional off-site copy ----------------------------------------------------
# A dump that only exists on the droplet dies with the droplet. Put it in a
# DIFFERENT region from the media Space so one regional incident cannot take both.
# Both paths are opt-in: configure one, or neither.
#
# The config archive rides along on the SAME target. Sending the dump off-site
# and leaving its configuration on the dead host is the exact failure the archive
# exists to close, so there is deliberately no separate knob to get that wrong.
OFFSITE=("$OUT")
if [ -n "$CONFIG_OUT" ]; then
  OFFSITE+=("$CONFIG_OUT")
fi
OFFSITE_ENCRYPTED=""

# Client-side encryption (optional): the config archive carries JWT_SECRET,
# every KEK and the DB/S3 passwords, and the dump carries every account. Sent in
# plaintext, anyone with read access to the bucket (a leaked key, a provider
# insider, a misconfigured ACL) owns the whole platform. With
# BACKUP_AGE_RECIPIENTS set, every OFFSITE file is encrypted to those age
# public keys BEFORE upload, so the host only ever holds the public half and a
# stolen host or bucket cannot decrypt old backups. Local copies stay plaintext
# on purpose: deploy/restore.sh reads them unchanged.
#
# Plaintext refusal: before v0.7.6 an env-file BACKUP_RCLONE_REMOTE was ignored,
# so upgrading silently STARTS uploading, to a bucket configured before age
# existed here, an archive holding JWT_SECRET and every KEK. So the config
# archive goes off-site only through age, an rclone `crypt` remote, or an
# explicit BACKUP_OFFSITE_PLAINTEXT=true. Otherwise the dump still goes (the
# operator asked for off-site, and a dump alone does not hand over the keys),
# the archive stays local, and the run exits non-zero at the end so systemd and
# the HEALTHCHECKS_URL /fail ping both say so. A warning alone was not enough:
# it was logged nightly into a journal nobody reads.
#
# rclone_remote_is_crypt — exit 0 only when BACKUP_RCLONE_REMOTE names a
# configured remote whose `type = crypt`. Anything it cannot prove (no colon,
# which rclone treats as a LOCAL path; an on-the-fly `:backend:` string; an
# alias over a crypt remote; rclone missing) counts as plaintext: the way out is
# one explicit setting, the cost of guessing wrong is every secret. Captured
# then matched, not piped into `grep -q`, which can SIGPIPE rclone under
# pipefail and turn a crypt remote into a false refusal.
rclone_remote_is_crypt() {
  local name conf
  case "${BACKUP_RCLONE_REMOTE:-}" in *:*) ;; *) return 1 ;; esac
  name="${BACKUP_RCLONE_REMOTE%%:*}"
  name="${name%%,*}"
  [ -n "$name" ] && command -v rclone >/dev/null 2>&1 || return 1
  conf="$(rclone config show "$name" 2>/dev/null)" || return 1
  grep -Eq '^[[:space:]]*type[[:space:]]*=[[:space:]]*crypt[[:space:]]*$' <<< "$conf"
}

AGE_ARGS=()
OFFSITE_REFUSED=""
NO_OFFSITE_FAIL=""
if [ -n "${BACKUP_RCLONE_REMOTE:-}${BACKUP_S3_URI:-}" ]; then
  if [ -n "$BACKUP_AGE_RECIPIENTS" ]; then
    command -v age >/dev/null 2>&1 \
      || die "BACKUP_AGE_RECIPIENTS is set but age is not installed — refusing to upload plaintext (apt install age)"
    # Space- or comma-separated native age1… keys. Not split on ssh-… keys: they
    # contain spaces. The age1 prefix check also stops a stray "-o" or "-i" from
    # being parsed by age as a flag.
    read -r -a AGE_RECIPIENTS <<< "${BACKUP_AGE_RECIPIENTS//,/ }"
    [ ${#AGE_RECIPIENTS[@]} -gt 0 ] || die "BACKUP_AGE_RECIPIENTS is set but lists no recipients"
    for r in "${AGE_RECIPIENTS[@]}"; do
      case "$r" in
        age1*) AGE_ARGS+=(-r "$r") ;;
        *) die "BACKUP_AGE_RECIPIENTS entry '$r' is not an age1… public key" ;;
      esac
    done
    # Hidden dir inside BACKUP_DIR (0700, umask 077) so ciphertext never lands
    # somewhere world-listable, and so prune_generation's globs never match it.
    ENC_DIR="$(mktemp -d "$BACKUP_DIR/.offsite-age.XXXXXX")"
    OFFSITE_ENCRYPTED=1
  elif [ -n "${BACKUP_RCLONE_REMOTE:-}" ] && rclone_remote_is_crypt; then
    log "off-site target is rclone crypt remote '${BACKUP_RCLONE_REMOTE%%:*}' — rclone encrypts before upload"
    OFFSITE_ENCRYPTED=1
  elif is_true "$BACKUP_OFFSITE_PLAINTEXT" || [ -z "$CONFIG_OUT" ]; then
    log "WARNING: off-site copies are PLAINTEXT and contain every secret (JWT_SECRET, all KEKs, DB/S3 passwords). Set BACKUP_AGE_RECIPIENTS=<age1… public key> to encrypt them before upload, or use an rclone crypt remote."
  else
    OFFSITE_REFUSED=1
    OFFSITE=("$OUT")
    log "REFUSING to upload $(basename "$CONFIG_OUT") off-site: it holds JWT_SECRET and every KEK, and this target would store it PLAINTEXT. The database dump is still uploaded; this run will exit non-zero. Pick ONE: (1) BACKUP_AGE_RECIPIENTS=<age1… public key> to encrypt before upload; (2) point BACKUP_RCLONE_REMOTE at an rclone remote of type = crypt; (3) set BACKUP_OFFSITE_PLAINTEXT=true in $ENV_FILE to accept plaintext."
  fi
  # The node archive holds a private key that BACKUP_OFFSITE_PLAINTEXT was
  # never asked about, so it goes off-site encrypted or not at all.
  if [ -n "$KUBO_OUT" ] && [ -n "$OFFSITE_ENCRYPTED" ]; then
    OFFSITE+=("$KUBO_OUT")
  elif [ -n "$KUBO_OUT" ]; then
    KUBO_FAIL="$(basename "$KUBO_OUT") holds the reference node's private identity key and was NOT uploaded: it goes off-site only encrypted (BACKUP_OFFSITE_PLAINTEXT does not cover it). Set BACKUP_AGE_RECIPIENTS=<age1… public key> or use an rclone remote of type = crypt. The local copy is kept."
  fi
fi

# stage_offsite <file> — sets UP_SRC (what to upload) and UP_NAME (its remote
# name). With recipients configured this encrypts to ENC_DIR and uploads
# "<name>.age"; a failed or empty encryption aborts the run. There is NO
# plaintext fallback: a backup job that quietly degrades to uploading secrets in
# the clear is worse than one that fails loudly and pages the dead-man's switch.
stage_offsite() {
  UP_SRC="$1"
  UP_NAME="$(basename "$1")"
  [ ${#AGE_ARGS[@]} -gt 0 ] || return 0
  UP_NAME="${UP_NAME}.age"
  UP_SRC="$ENC_DIR/$UP_NAME"
  if ! age "${AGE_ARGS[@]}" -o "$UP_SRC" "$1" || [ ! -s "$UP_SRC" ]; then
    rm -f "$UP_SRC"
    die "age failed to encrypt $(basename "$1") — NOT uploading it"
  fi
}

if [ -n "${BACKUP_RCLONE_REMOTE:-}" ]; then
  if command -v rclone >/dev/null 2>&1; then
    for f in "${OFFSITE[@]}"; do
      stage_offsite "$f"
      log "uploading $UP_NAME to rclone remote ${BACKUP_RCLONE_REMOTE}"
      rclone copyto "$UP_SRC" "${BACKUP_RCLONE_REMOTE%/}/$UP_NAME"
      [ "$UP_SRC" = "$f" ] || rm -f "$UP_SRC"
    done
  else
    die "BACKUP_RCLONE_REMOTE is set but rclone is not installed"
  fi
elif [ -n "${BACKUP_S3_URI:-}" ]; then
  if command -v aws >/dev/null 2>&1; then
    for f in "${OFFSITE[@]}"; do
      stage_offsite "$f"
      log "uploading $UP_NAME to ${BACKUP_S3_URI}"
      # BACKUP_S3_ENDPOINT is required for DO Spaces / MinIO and must include the
      # scheme here (unlike the application's STORAGE_S3_ENDPOINT, which must not).
      aws ${BACKUP_S3_ENDPOINT:+--endpoint-url "$BACKUP_S3_ENDPOINT"} \
        s3 cp "$UP_SRC" "${BACKUP_S3_URI%/}/$UP_NAME"
      [ "$UP_SRC" = "$f" ] || rm -f "$UP_SRC"
    done
  else
    die "BACKUP_S3_URI is set but the aws CLI is not installed"
  fi
else
  # Failures here are RECORDED and raised after the retention pass (below), the
  # same way OFFSITE_REFUSED is: dying here skipped pruning, so a nightly run with
  # a lost remote wrote a full pair every night and never freed one, filling the
  # database host's disk. The pair just written is in the newest day, which the
  # retention policy always keeps.
  if is_true "$BACKUP_REQUIRE_OFFSITE"; then
    NO_OFFSITE_FAIL="BACKUP_REQUIRE_OFFSITE is set but no off-site target is configured (BACKUP_RCLONE_REMOTE or BACKUP_S3_URI, from the environment or $ENV_FILE). Local copy: $OUT. last_success NOT updated."
  elif [ -z "${INVOCATION_ID:-}" ] && [ -z "$TARGET_EXPORTED" ] && host_file_names_target; then
    NO_OFFSITE_FAIL="this host looks set up for off-site copies ($BACKUP_HOST_ENV_FILE names a target or cannot be read) but this run has no target: NOTHING went off-site. Local copy: $OUT. last_success NOT updated. Durable fix: put BACKUP_RCLONE_REMOTE (or BACKUP_S3_URI) in $ENV_FILE so hand, make and cron runs upload (RCLONE_CONFIG / AWS_* must still come from the caller's environment). If this host uses the vidra-backup systemd unit and 'systemctl cat vidra-backup.service' shows an EnvironmentFile line, 'sudo systemctl start vidra-backup.service' runs with that environment; confirm the upload line in 'journalctl -u vidra-backup.service'. Local-only on purpose: BACKUP_RCLONE_REMOTE= ./deploy/backup.sh"
  else
    log "no off-site target configured (set BACKUP_RCLONE_REMOTE or BACKUP_S3_URI) — LOCAL COPY ONLY"
  fi
fi

# --- retention -----------------------------------------------------------------
# prune_generation <label> <stamp-offset> <file>... — apply the 14-daily +
# 8-weekly policy to ONE family of generated filenames. Called once per family
# (dumps, config archives) rather than forked into two awk programs: two copies
# of a bucketing rule drift, and a retention rule that keeps 8 weeks of dumps
# next to 3 weeks of the configuration needed to restore them is a recovery
# that fails at exactly the moment it is being relied on.
#
# <stamp-offset> is the 1-based index of the UTC stamp's first character in the
# basename, which is all that differs between the families:
#   vidra-YYYYMMDDTHHMMSSZ.dump.gz            -> 7   ("vidra-"        is 6)
#   vidra-config-YYYYMMDDTHHMMSSZ.tar.gz      -> 14  ("vidra-config-" is 13)
#
# Newest-first listing; the timestamp format sorts lexicographically the same way
# it sorts chronologically, so no stat(1) portability problems.
#
# The week bucket is computed as a Julian day number divided by 7. Deliberately
# pure arithmetic: `date -d` is GNU-only and mawk (Ubuntu's default awk) has no
# mktime(), so anything else would be silently wrong on one platform or the other.
prune_generation() {
  local label="$1" off="$2" delete_list
  shift 2
  delete_list="$(
    # shellcheck disable=SC2012  # ls is deliberate: these names are generated by this
    # script, so they are alphanumeric by construction and `sort -r` on them is exactly
    # reverse-chronological. find(1) would need -printf (GNU-only) to sort the same way.
    # `|| true` because an unmatched glob arrives here as a literal and must be an empty
    # list, not a failed pipeline under `set -o pipefail`.
    { ls -1 -- "$@" 2>/dev/null || true; } | sort -r | awk -v kd="$KEEP_DAILY" -v kw="$KEEP_WEEKLY" -v off="$off" '
      function jdn(y, m, d,   a) {
        a = int((m - 14) / 12)
        return int((1461 * (y + 4800 + a)) / 4) \
             + int((367 * (m - 2 - 12 * a)) / 12) \
             - int((3 * int((y + 4900 + a) / 100)) / 4) \
             + d - 32075
      }
      {
        n = split($0, parts, "/"); f = parts[n]
        y = substr(f, off, 4) + 0; mo = substr(f, off + 4, 2) + 0; da = substr(f, off + 6, 2) + 0
        if (y == 0) next                      # unrecognised name: never delete it
        day  = substr(f, off, 8)
        week = int(jdn(y, mo, da) / 7)

        keep = 0
        if (!(day in seenDay)) { seenDay[day] = ++nDay }
        if (seenDay[day] <= kd) keep = 1      # every file on the newest kd days

        if (!(week in seenWeek)) {            # newest file of the newest kw weeks
          seenWeek[week] = ++nWeek
          if (nWeek <= kw) keep = 1
        }

        if (!keep) print $0
      }
    '
  )"
  if [ -n "$delete_list" ]; then
    printf '%s\n' "$delete_list" | while IFS= read -r f; do
      log "pruning $(basename "$f")"
      rm -f -- "$f"
    done
  else
    log "nothing to prune among the ${label}"
  fi
}

log "pruning: keeping ${KEEP_DAILY} daily + ${KEEP_WEEKLY} weekly"
prune_generation "database dumps"   7  "$BACKUP_DIR"/vidra-*.dump.gz
prune_generation "config archives" 14  "$BACKUP_DIR"/vidra-config-*.tar.gz
prune_generation "reference node archives" 22 "$BACKUP_DIR"/vidra-ipfs-reference-*.tar.gz

# --- refused config upload ------------------------------------------------------
# Fail AFTER retention and BEFORE the success marker. A refused run is treated
# exactly like a failed `rclone copyto` (which set -e already turns into an exit
# before this point): the local pair is good and stays, but the off-site set the
# operator configured is incomplete, so last_success must not claim a full
# backup. Not advancing it also gives doctor's 26-hour age check a second,
# independent alarm, in case the unit's red state and the /fail ping are both
# missed.
if [ -n "$NO_OFFSITE_FAIL" ]; then
  die "$NO_OFFSITE_FAIL"
fi
if [ -n "$KUBO_FAIL" ]; then
  die "ipfs-reference: $KUBO_FAIL The database dump and config archive were written. last_success not updated."
fi
if [ -n "$OFFSITE_REFUSED" ]; then
  die "local backup written ($(basename "$OUT"), $(basename "$CONFIG_OUT")); off-site got the dump but NOT the config archive (plaintext refused, see above) — last_success not updated"
fi

# --- success marker ------------------------------------------------------------
# Machine-readable "when did a backup last actually succeed". Point a file-age
# check or the RUNBOOK at this rather than at the directory listing, which also
# contains failures from before the .part rename.
#
# THE FORMAT IS `<RFC3339Z> <basename-of-dump>` AND IT IS PARSED ELSEWHERE:
# vidra-core's doctor (internal/doctor/checks_state.go) splits on the first
# space and time.Parse's field one as RFC3339, failing back to the file's mtime,
# to decide whether the newest backup is inside its 26-hour window. The config
# archive deliberately does NOT change this line — it gets its own log line
# instead. A second filename here would either be swallowed by that split (a
# silent no-op) or, if the format were "improved" to a list, break an age check
# whose whole job is to be the last thing that still works when everything else
# has stopped reporting.
#
# WRITTEN BESIDE AND RENAMED, never truncated in place: one manual
# `sudo ./deploy/backup.sh` leaves a root-owned 0600 last_success, and the 03:15
# timer runs as the service user, which owns backups/ but not that file. A `>`
# through it fails AFTER the dump, the unit goes red, and doctor's fix ("run
# backup.sh again") repeats the loop. mv needs only the directory.
printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(basename "$OUT")" > "$BACKUP_DIR/last_success.part"
mv -f "$BACKUP_DIR/last_success.part" "$BACKUP_DIR/last_success"

hc_ping
if [ -n "$CONFIG_OUT" ]; then
  log "done — database $(basename "$OUT"), config $(basename "$CONFIG_OUT")"
else
  log "done — database $(basename "$OUT"); NO config archive (see the warning above)"
fi
