#!/usr/bin/env bash
# shellcheck shell=bash
#
# deploy/lib.sh — the parts of the production compose invocation that every
# script touching the running stack MUST agree on. SOURCED, never executed:
# `. "$REPO_ROOT/deploy/lib.sh"`.
#
# WHY THIS FILE EXISTS: deploy.sh, rollback.sh, restore.sh, backup.sh and
# deploy/compose.sh all address the SAME docker-compose project. If two of them
# assemble a different `-f` chain or a different `--profile` set, `ps -q
# postgres` and `up -d` resolve against different renderings of that project —
# `backup.sh` dumps a database `deploy.sh` is not migrating, or `prod-config`
# validates a stack nobody runs. That is not a theoretical drift: this block
# lived as five copies, kept in step by a comment asking future editors to paste
# carefully, and the fifth (the Makefile's PROD_COMPOSE) had already fallen
# behind — it hardcoded `--profile core --profile frontend`, ignored both
# external-datastore overlays, and reported "renders cleanly" for an
# external-Postgres env file while rendering the BUNDLED postgres.
#
# CONTRACT FOR THE CALLER (all five already satisfy it, source this after them):
#   * ENV_FILE  — set, and the file exists. Read at CALL time, not source time.
#   * log()     — defined. The messages below carry the caller's own [tag]
#                 prefix on purpose, so a line about external datastores reads
#                 as `[backup]` or `[deploy]` rather than as coming from here.
#   * die()     — defined, for the refusals in vidra_compose_chain.
#
# PROVIDES
#   env_get KEY [DEFAULT]  value from the process env, else $ENV_FILE, else DEFAULT
#   is_true VALUE          exit 0 for the spellings of "yes" an operator types
#   edge_profile           prints `edge` unless VIDRA_TLS_MODE=external
#   ipfs_reference_problem why IPFS_REFERENCE_ENABLED cannot work, or nothing
#   vidra_compose_chain [refuse|warn]  sets COMPOSE=(...), EXTERNAL_POSTGRES, EXTERNAL_REDIS
#   is_bundle_tree ROOT    exit 0 when ROOT was unpacked, not cloned
#   bundle_manifest_get ROOT KEY [DEFAULT]   one value from vidra-bundle.manifest
#   env_snapshot FILE ROOT keeps 10 timestamped generations of an env file
#   fetch_release_record TAG DEST   best-effort https download of a release
#                          record this tree cannot carry yet; never fatal
#   release_mapping_check ROOT MODE CORE USER SEARCH
#                          exit 0 when releases/ allows this tag triple
#   postgres_major_check   0 when the model starts the bundled postgres on the
#                          major its data directory is at; 1 mismatch, 2 unknown

# Keep the lock on the same open file description as the caller. A Python or
# Go parent can pass any descriptor; standalone Bash 3.2 reserves descriptor 9.
vidra_maintenance_lock() {
  local root="$1" helper="$1/deploy/snapshot_lock.py" lock="$1/backups/.vidra-maintenance.lock"
  if [ ! -f "$helper" ]; then
    # Older/minimal trees predate install snapshots. Missing just the helper
    # in a snapshot-capable install, or during a nested upgrade, is a refusal.
    if [ -e "$root/deploy/snapshots.py" ] || [ -e "$lock" ] || [ -n "${VIDRA_MAINTENANCE_LOCK_FD:-}" ]; then
      die "missing $helper in a maintenance-enabled install; restore the deployment helpers"
    fi
    return 0
  fi
  if [ -z "${VIDRA_MAINTENANCE_LOCK_FD:-}" ]; then
    # On the first run Python creates the private file with the install owner's
    # permissions. The actual claim below also arbitrates competing first runs.
    if [ ! -f "$lock" ]; then python3 "$helper" "$root" || die "maintenance lock unavailable"; fi
    exec 9<>"$lock" || die "cannot open the installation maintenance lock"
    export VIDRA_MAINTENANCE_LOCK_FD=9
  fi
  python3 "$helper" "$root" || die "maintenance lock unavailable"
}

# Reads KEY from the env file WITHOUT sourcing it — that file is operator-edited
# and holds secrets; `source`ing it would execute whatever is in there. A real
# exported environment variable of the same name wins, so
# `POSTGRES_DB=other ./deploy/backup.sh` works for one-off runs.
#
# shellcheck disable=SC2154  # ENV_FILE is the caller's, per the contract above.
env_get() {
  local key="$1" def="${2-}" val
  val="$(printenv "$key" 2>/dev/null || true)"
  if [ -z "$val" ]; then
    val="$(sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" | tail -n1 | tr -d '\r')"
    case "$val" in
      \"*\") val="${val%\"}"; val="${val#\"}" ;;
      \'*\') val="${val%\'}"; val="${val#\'}" ;;
    esac
  fi
  printf '%s' "${val:-$def}"
}

# `is_true` rather than `= true` because operators type true/yes/1
# interchangeably and a typo silently starts a second, empty database next to
# the managed one.
#
# THIS WORD LIST IS THE CONTRACT between the shell here and vidra-core's setup
# engine. The engine only ever WRITES literal `true`/`false`; this list is the
# wider set it must be safe to READ. Do not narrow it — an env file hand-edited
# to `yes` predates the engine and still has to work.
is_true() {
  case "$1" in
    true|TRUE|True|yes|YES|Yes|1|on|ON|On) return 0 ;;
    *) return 1 ;;
  esac
}

# edge_profile — prints `edge` when this deployment runs Vidra's own Caddy, and
# nothing when it does not. Called unquoted inside the profile loop below, so
# "nothing" contributes no word at all.
#
# WHY THE ENGINE DECIDES AND NOT THE OPERATOR: docker-compose.prod.yml's caddy
# service is on the `edge` profile, and if that profile had to be typed into
# VIDRA_COMPOSE_PROFILES then every env file written before this change — every
# one in existence — would silently stop starting the TLS terminator on its next
# deploy. The whole site, gone, because a compose file grew a profile. So the
# rule is inverted: caddy is ON unless the env file says somebody else is
# terminating TLS.
#
# `external` is the ONLY mode that turns it off. plain-http still runs Caddy (as
# a plain-HTTP site — one managed front door, whatever the scheme), and an unset
# or unrecognised value keeps it too: an operator who typos the mode gets a
# refusal from deploy.sh's mode switch, not a silently edge-less stack.
edge_profile() {
  case "$(env_get VIDRA_TLS_MODE acme)" in
    external) ;;
    *) printf 'edge' ;;
  esac
}

# ipfs_reference_problem — print why IPFS_REFERENCE_ENABLED cannot work as
# ruled, or nothing. vidra_compose_chain decides what a finding stops (see its
# GUARD MODE): deploy.sh refuses, every other caller warns.
#
# 1. IPFS_GATEWAY_URL must NOT be on this site's host. The profile serves
#    verified playback at PUBLIC_BASE_URL/ipfs/*. A copy-mirror gateway on the
#    same host would answer the same paths: Caddy's /ipfs/* route would shadow
#    one of them, and vidra-core's QoE classifier (core#696) books same-origin
#    /ipfs/ as the unverified gateway in that configuration, so verified
#    first-frame times could never be measured. Compared by HOSTNAME, which is
#    stricter than an origin match on purpose: an http:// gateway URL on this
#    host is redirected by Caddy to https:// and lands on the same route.
#    Percent-escapes, backslashes and non-ASCII are refused in BOTH URLs rather
#    than normalised: those are where two parsers disagree about the host, and
#    an env file has no reason to need them (write an IDN as its xn-- A-label).
# 2. Caddy must be this deployment's edge. The gateway network is joined by
#    Vidra's Caddy and nothing else; under VIDRA_TLS_MODE=external there is no
#    Caddy in the project and the node would be reachable by no one.
# 3. IPFS_REFERENCE_RPC_TOKEN_FILE must be set. The overlay asserts it with
#    `:?`, so without it EVERY compose command on this chain (ps, exec, stop,
#    a backup's dump) fails to render. Naming it here turns Compose's bare
#    interpolation error into a sentence; it cannot keep the warn-mode
#    callers alive, because their next compose call still fails to render.
#    IPFS_REFERENCE_ORIGIN_DATABASE_URL is the same case: the origin's own
#    Postgres login, which the overlay also asserts.
ipfs_reference_problem() {
  local rc=0 key
  for key in IPFS_REFERENCE_RPC_TOKEN_FILE IPFS_REFERENCE_ORIGIN_DATABASE_URL; do
    if [ -z "$(env_get "$key" '')" ]; then
      printf '%s' "IPFS_REFERENCE_ENABLED=true but ${key} is not set: docker-compose.ipfs-reference.yml requires it, so every compose command on this chain will fail to render until it is set or the reference profile is turned off."
      return 0
    fi
  done
  if [ "$(env_get VIDRA_TLS_MODE acme)" = external ]; then
    printf '%s' "IPFS_REFERENCE_ENABLED=true needs Vidra's own Caddy (the /ipfs/* route lives there), but VIDRA_TLS_MODE=external runs none. Turn the reference profile off."
    return 0
  fi
  python3 - "$(env_get PUBLIC_BASE_URL '')" "$(env_get IPFS_GATEWAY_URL '')" <<'PY' || rc=$?
import sys
from urllib.parse import urlsplit

def host(raw):
    raw = raw.strip()
    if not raw.isascii() or "%" in raw or "\\" in raw:
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme.lower() not in ("http", "https"):
            return None
        return (parts.hostname or "").rstrip(".").lower() or None
    except ValueError:
        return None

public, gateway = sys.argv[1], sys.argv[2]
if host(public) is None:
    sys.exit(2)
if gateway.strip() and host(gateway) in (None, host(public)):
    sys.exit(3)
PY
  case "$rc" in
    0) ;;
    2) printf '%s' "IPFS_REFERENCE_ENABLED=true needs a plain-ASCII http(s) PUBLIC_BASE_URL (no %-escapes or backslashes) to check IPFS_GATEWAY_URL against." ;;
    3) printf '%s' "IPFS_REFERENCE_ENABLED=true conflicts with IPFS_GATEWAY_URL: it is on this site's host, or is not a plain-ASCII http(s) URL (no %-escapes or backslashes). The reference profile serves /ipfs/* on PUBLIC_BASE_URL, so a copy-mirror gateway there would collide with it and verified playback could not be measured. Put the copy-mirror gateway on its own hostname, or turn the reference profile off." ;;
    *) printf '%s' "IPFS_REFERENCE_ENABLED=true: could not check IPFS_GATEWAY_URL (python3 exit $rc)." ;;
  esac
}

# MIN_IPFS_REFERENCE_CORE_TAG — the first vidra-core release that can RUN the
# reference profile: enrol a video, serve it, and take it off the node again.
# deploy.sh refuses IPFS_REFERENCE_ENABLED=true on an older core, and
# rollback.sh refuses to roll an enabled instance back below it (its override
# still applies). Never lower it. An EMPTY value means "no such release
# exists" and refuses every core.
#
# Why not v0.7.45, the first release with the enroller and origin: run against
# a real node (tests/ipfs-reference-smoke.mjs, core v0.7.58, Kubo 0.43.2) that
# code enrols and serves a video correctly and then cannot withdraw it. A video
# made private stays partly readable at /ipfs/* for good. v0.7.59 was cut from
# a commit before the fix and has the same defect. v0.7.60 is v0.7.59 plus the
# fix (vidra-core #64 and #65) and nothing else.
#
# WHY THIS WAS SET BEFORE v0.7.60 WAS PUBLISHED: pin-release.sh moves this
# checkout to the release's tag, and the no-git bundle is built from it, so the
# tree tagged v0.7.60 has to carry the floor already or no instance pinned to
# v0.7.60 could turn the profile on. Until that release exists the value only
# refuses, which is what the empty value did.
# Read by deploy.sh's require_ipfs_reference_core and rollback.sh's
# ipfs_reference_floor_gate.
# shellcheck disable=SC2034  # read by the scripts that source this file
MIN_IPFS_REFERENCE_CORE_TAG="v0.7.60"

# vidra_compose_chain — build the compose invocation from the env file rather
# than hardcoding it, so `vidra setup` can change the SHAPE of the stack
# (external datastores, extra profiles) without editing any of these scripts.
#
# Sets three globals, deliberately: the callers use `"${COMPOSE[@]}"` dozens of
# times and branch on the two flags (backup.sh and restore.sh refuse outright
# when Postgres is managed elsewhere).
#
# An env file that predates these keys — or sets them empty — produces exactly
# the command line these scripts used before there were any, plus the `edge`
# profile that now carries the caddy service (see edge_profile above; the
# service used to have no profile, so this is the same set of containers):
#   docker compose -f docker-compose.yml -f docker-compose.prod.yml \
#     --env-file "$ENV_FILE" --profile core --profile frontend --profile edge
#
# GUARD MODE, the optional first argument: `refuse` (the default) or `warn`. A
# finding may only stop what it predicts. An unworkable reference-profile
# setting predicts a broken /ipfs/* route, so deploy.sh, which rolls the stack
# forward, refuses it. Every other caller passes `warn` and still builds the
# SAME chain, so it addresses the project as it is actually running: backup.sh,
# restore.sh, rollback.sh, peertube-source-sync.sh, and compose.sh, the
# pass-through that snapshot restores, the certificate sync, recovery hints and
# the documented node-stop command all run through.
vidra_compose_chain() {
  local profile seen_profiles="" guard_mode="${1:-refuse}" problem
  case "$guard_mode" in
    refuse|warn) ;;
    *) die "vidra_compose_chain: guard mode must be refuse or warn, got '${guard_mode}'" ;;
  esac

  COMPOSE=(docker compose
    -f docker-compose.yml
    -f docker-compose.prod.yml)

  if is_true "$(env_get VIDRA_SOURCE_BUILD false)"; then
    COMPOSE+=(-f docker-compose.source.yml)
  fi

  if [ -n "$(env_get IPFS_REFERENCE_STATUS_DIR '')" ]; then
    COMPOSE+=(-f docker-compose.ipfs-reference-status.yml)
  fi

  if [ -n "$(env_get IPFS_REFERENCE_PLAYBACK_DIR '')" ]; then
    COMPOSE+=(-f docker-compose.ipfs-reference-playback.yml)
  fi

  if [ -n "$(env_get UPLOAD_NORMALIZER_DIR '')" ]; then
    COMPOSE+=(-f docker-compose.processed-uploads.yml)
  fi

  if is_true "$(env_get IPFS_MANAGED_NODE false)"; then
    COMPOSE+=(-f docker-compose.ipfs-managed.yml)
  fi

  # The reference node (verified IPFS playback). The overlay and its profile go
  # in TOGETHER or not at all: the overlay also re-points Caddy's /ipfs/*
  # snippet, so the file without the profile would open a route to no node.
  local reference_profile=""
  if is_true "$(env_get IPFS_REFERENCE_ENABLED false)"; then
    problem="$(ipfs_reference_problem)"
    if [ -n "$problem" ]; then
      if [ "$guard_mode" = refuse ]; then die "$problem"; fi
      log "WARNING: $problem (continuing: this script does not change the reference node; deploy.sh will refuse until it is fixed)"
    fi
    # Set but not visible from here is only ever a warning: the deploy user may
    # not be able to see a root-owned directory the Docker daemon can, so a
    # missing file is not proof. If it really is missing, the node fails to
    # start; nothing else does.
    local token_file
    token_file="$(env_get IPFS_REFERENCE_RPC_TOKEN_FILE '')"
    if [ -n "$token_file" ] && [ ! -e "$token_file" ]; then
      log "WARNING: IPFS_REFERENCE_RPC_TOKEN_FILE=${token_file} does not exist (or is not visible to this user); ipfs-reference-kubo will not start without it."
    fi
    COMPOSE+=(-f docker-compose.ipfs-reference.yml)
    # The origin and the enroller run the core image. On a source-built
    # installation that is the local build, exactly as for api and worker;
    # without this they would pull a published image the api is not running.
    if is_true "$(env_get VIDRA_SOURCE_BUILD false)"; then
      COMPOSE+=(-f docker-compose.ipfs-reference-source.yml)
    fi
    reference_profile=ipfs-reference
  fi

  LOCAL_ATPROTO_PDS=0
  if is_true "$(env_get ATPROTO_ENABLED false)" && [ -z "$(env_get ATPROTO_PDS_URL '')" ]; then
    # Read by deploy.sh before its first Compose render.
    # shellcheck disable=SC2034
    LOCAL_ATPROTO_PDS=1
    VIDRA_LOCAL_PDS_HOST="$(python3 "$REPO_ROOT/deploy/atproto-pds.py" --hostname "$(env_get PUBLIC_BASE_URL '')")" || die "invalid hostname for the local PDS"
    export VIDRA_LOCAL_PDS_HOST
    COMPOSE+=(-f docker-compose.atproto-pds.yml)
  fi

  # External/managed datastores. Each overlay parks the bundled service on a
  # profile nothing enables and deletes every depends_on edge that named it —
  # leaving one in place makes the whole project INVALID, not merely wasteful
  # ("service search-migrate depends on undefined service postgres"). See the
  # header of docker-compose.external-postgres.yml for the merge-tag reasoning.
  #
  # Both overlays MUST come after docker-compose.prod.yml (they build on its
  # `!reset` tags and `${...:?}` assertions), and postgres before redis so every
  # host renders the same chain.
  EXTERNAL_POSTGRES=0
  EXTERNAL_REDIS=0
  if is_true "$(env_get VIDRA_EXTERNAL_POSTGRES false)"; then
    EXTERNAL_POSTGRES=1
    COMPOSE+=(-f docker-compose.external-postgres.yml)
  fi
  if is_true "$(env_get VIDRA_EXTERNAL_REDIS false)"; then
    EXTERNAL_REDIS=1
    COMPOSE+=(-f docker-compose.external-redis.yml)
  fi

  COMPOSE+=(--env-file "$ENV_FILE")

  # Profiles: VIDRA_COMPOSE_PROFILES (default `core frontend` — exactly what
  # these scripts hardcoded before) plus EXTRA_COMPOSE_PROFILES, which stays a
  # separate key because `vidra setup` rewrites the first and the operator owns
  # the second. Both are space-separated lists, so the command substitutions are
  # deliberately unquoted. Duplicates are collapsed in first-seen order: passing
  # --profile core twice changes nothing, but it makes two `ps` outputs annoying
  # to compare.
  # shellcheck disable=SC2046  # word splitting is the point: these are lists.
  for profile in $(env_get VIDRA_COMPOSE_PROFILES "core frontend") $(env_get EXTRA_COMPOSE_PROFILES "") $(edge_profile) $reference_profile; do
    case " $seen_profiles " in
      *" $profile "*) continue ;;
    esac
    seen_profiles="$seen_profiles $profile"
    COMPOSE+=(--profile "$profile")
  done

  if [ "$EXTERNAL_POSTGRES" -eq 1 ] || [ "$EXTERNAL_REDIS" -eq 1 ]; then
    log "external datastores: postgres=${EXTERNAL_POSTGRES} redis=${EXTERNAL_REDIS} (the bundled service is disabled by its overlay)"
  fi
}

# is_bundle_tree ROOT — exit 0 when ROOT was UNPACKED from a release bundle
# rather than cloned, and 1 when it is an ordinary git checkout.
#
# TWO CONDITIONS, AND BOTH MATTER. `vidra-bundle.manifest` is written only by
# deploy/make-bundle.sh and is gitignored, so its presence says "unpacked". But
# an operator may perfectly well `git clone` this repo INTO a directory that
# still has an old manifest lying around, or unpack a bundle on top of a
# checkout — and in that tree the component checkouts really are there, with
# their tags and their migrations, so the git path is both available and better.
# Requiring vidra-core/.git to be ABSENT makes the answer describe the tree that
# actually exists instead of an artefact of how it was made.
#
# Neither marker — no manifest and no vidra-core/.git, i.e. somebody copied a
# directory tree by hand — is deliberately NOT a bundle: the callers then reach
# their original "exists but is not a git checkout" refusal, which is still the
# right answer for a tree nobody can identify.
is_bundle_tree() {
  [ -f "$1/vidra-bundle.manifest" ] && [ ! -d "$1/vidra-core/.git" ]
}

# bundle_manifest_get ROOT KEY [DEFAULT] — one value out of the manifest.
#
# Read the same way env_get reads the env file, and for a weaker version of the
# same reason: the file is `key=value` lines with comments, it is not shell, and
# sourcing a file that arrived inside a downloaded tarball to extract four
# strings would be an extraordinary way to execute somebody else's code. Unlike
# env_get there is no process-env precedence — these values describe the artefact
# on disk, and an environment variable cannot change what a tarball contains.
bundle_manifest_get() {
  local root="$1" key="$2" def="${3-}" val
  val="$(sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" "$root/vidra-bundle.manifest" 2>/dev/null | tail -n1 | tr -d '\r')"
  printf '%s' "${val:-$def}"
}

# env_snapshot <env-file> <repo-root> — copy the env file into
# <repo-root>/backups/env-history/<basename>.<UTC %Y%m%dT%H%M%SZ> and keep the
# ten newest snapshots OF THAT BASENAME.
#
# WHY A DIRECTORY AND NOT ANOTHER .bak: `cp "$ENV_FILE" "$ENV_FILE.bak"` records
# exactly ONE generation, and it is overwritten by the next run. Two rollbacks in
# an incident — v0.3.0 is bad, roll to v0.2.1, that is bad too, roll to v0.2.0 —
# and the .bak now holds v0.2.1, the state nobody wants to return to. The tags
# you were serving before the incident started are gone, and they are exactly
# what the incident notes need. Ten generations is cheap (an env file is a couple
# of kilobytes) and covers any plausible run of rollbacks.
#
# THE PATH SHAPE IS A CROSS-LANGUAGE CONTRACT. `vidra update` writes the same
# history from Go; both must agree on the directory, the separator and the stamp
# format or the two halves prune each other's snapshots (or, worse, neither
# prunes and the directory grows without bound). Change it in one place only by
# changing it in both.
#
# The stamp is UTC and fixed-width for the same reason backup.sh's is: these
# names sort lexicographically exactly as they sort chronologically, so the
# retention pass below needs no stat(1), no `date -d` and no mktime().
#
# 0700 on the directory and 0600 on each file because these ARE the secrets —
# JWT_SECRET, POSTGRES_PASSWORD, MFA_KEY_KEK. `cat >` under `umask 077`, not
# `cp` then `chmod`: cp creates the destination with the SOURCE's mode (so a
# hand-created 0644 env file would be copied 0644), and a later chmod leaves a
# window, however short, in which the whole host can read the key-encryption key.
#
# shellcheck disable=SC2154  # log() is the caller's, per the contract above.
env_snapshot() {
  local src="$1" root="$2" base dir stamp dest keep stale
  base="$(basename "$src")"
  dir="$root/backups/env-history"
  keep="${VIDRA_ENV_HISTORY_KEEP:-10}"

  mkdir -p "$dir"
  chmod 700 "$dir"
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  dest="$dir/${base}.${stamp}"
  ( umask 077; cat "$src" > "$dest" )
  log "env snapshot: backups/env-history/${base}.${stamp}"

  # Only this basename's own snapshots, and only names whose suffix really is a
  # stamp: env/staging.env and env/production.env share the directory, and
  # `production.env.*` would otherwise also sweep a hypothetical
  # `production.env.old.<stamp>`. The character classes are spelled out instead
  # of using {8}/{6} because mawk — Ubuntu's default awk, which is what runs this
  # on a droplet — has not always supported interval expressions.
  stale="$(
    { ls -1 -- "$dir" 2>/dev/null || true; } | awk -v b="$base" '
      {
        n = length(b)
        if (substr($0, 1, n + 1) != b ".") next
        s = substr($0, n + 2)
        if (s ~ /^[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z$/) print
      }
    ' | sort -r | tail -n +"$((keep + 1))"
  )"
  if [ -n "$stale" ]; then
    printf '%s\n' "$stale" | while IFS= read -r f; do
      log "pruning env snapshot $f"
      rm -f -- "$dir/$f"
    done
  fi
}

# Set KEY=VAL in $ENV_FILE, in place, via a temp file + cat rather than `sed -i`,
# whose syntax differs between GNU and BSD sed. Appends the key when it is not
# already present, so this also works on an env file that inherited its tags
# from the shell. Lived in rollback.sh until pin-release.sh needed the same
# rewrite; one copy, so the two can never disagree about what a pin looks like.
# Uses the caller's log() and ENV_FILE, per the contract above.
# shellcheck disable=SC2154
env_set_key() {
  local key="$1" val="$2" tmp
  [ -n "$val" ] || return 0
  tmp="$(mktemp)"
  if grep -qE "^[[:space:]]*${key}[[:space:]]*=" "$ENV_FILE"; then
    awk -v k="$key" -v v="$val" '
      $0 ~ "^[[:space:]]*" k "[[:space:]]*=" { print k "=" v; next }
      { print }
    ' "$ENV_FILE" > "$tmp"
  else
    cat "$ENV_FILE" > "$tmp"
    printf '%s=%s\n' "$key" "$val" >> "$tmp"
  fi
  cat "$tmp" > "$ENV_FILE"
  rm -f "$tmp"
  log "set ${key}=${val}"
}

# fetch_release_record TAG DEST — download releases/TAG.json to DEST. Exit 0
# with the record there, 1 otherwise, having LOGGED why and the exact curl to
# run by hand. Uses the caller's log(), per the contract above.
#
# WHY A PREFLIGHT REACHES THE NETWORK AT ALL. deploy/release.sh pushes this
# repository's tag BEFORE it publishes the component releases, because
# vidra-core's release-assets workflow checks the meta repo out at that tag to
# build vidra-bundle_<TAG>.tar.gz and fails the job if the tag is not there. No
# image — and so no digest — exists at that moment, so releases/<TAG>.json is
# written after the publish and lands on main in a PR. A vN tree and the vN
# bundle therefore carry records only up to v(N-1), and deploying the NEWEST
# release compared three tag strings and nothing else: not that these images
# were released together, and not a digest pin on any of them. Downloading the
# record is the only way to close that without rewriting a published,
# checksummed release asset out from under whoever already downloaded it.
#
# curl and not git, deliberately: the beta host runs an UNPACKED bundle tree
# with no git anywhere, and it is the host this has to work on.
#
# WHY NO FAILURE HERE MAY BE FATAL. A record that could not be downloaded
# predicts nothing about the images being deployed, and a finding may only stop
# what it predicts. 404 (the record PR has not merged yet), a timeout, an
# airgapped host, a captive portal, no curl at all: every one of them leaves the
# run with exactly the verdict it already had, plus a warning naming the URL.
# The one thing that stops a deploy is a record that LOADS and CONTRADICTS the
# pins, and that verdict belongs to deploy/release-mapping.py, not here.
# The record source the bundle's own TLS trust anchor already covers: the same
# GitHub repository that served vidra-bundle_<TAG>.tar.gz. Anything else is the
# operator's deliberate choice and is logged as such (see releases/README.md,
# "Trust model").
VIDRA_RECORD_DEFAULT_BASE_URL='https://raw.githubusercontent.com/yegamble/vidra/main/releases'

fetch_release_record() {
  local tag="$1" dest="$2" base url safe_url tmp why switch sub=0 semver_re bytes
  local max=262144   # 256 KiB. A record is ~2 KiB; anything near this is a page, not a record.
  RECORD_FETCHED_FROM=''

  # THE AIRGAPPED SWITCH, read through env_get so it works from the env file
  # and the process environment alike, exactly like VIDRA_SKIP_DNS_PREFLIGHT.
  # Checked FIRST, so a host that turned it off is never seen reaching out and
  # never pays the timeout.
  #
  # NORMALISED HERE, not in env_get. env_get hands back the raw remainder of
  # the line, so `VIDRA_RECORD_FETCH=off  # airgapped` arrived as the whole
  # string "off  # airgapped", matched none of the words and FETCHED ANYWAY —
  # silently doing the one thing the operator wrote that line to prevent. A
  # trailing space did it too. Compose reads an unquoted value the same way
  # this now does (cut at ` #`, trim); the word list mirrors is_true's, because
  # env files are hand-edited and "no" gets typed several ways. Deliberately
  # local: env_get is read by a dozen other keys whose values legitimately
  # contain `#`, and widening it in this change would be a blind edit.
  switch="$(env_get VIDRA_RECORD_FETCH '')"
  switch="${switch%%#*}"
  switch="${switch#"${switch%%[![:space:]]*}"}"
  switch="${switch%"${switch##*[![:space:]]}"}"
  switch="$(printf '%s' "$switch" | tr '[:upper:]' '[:lower:]')"
  case "$switch" in
    off|false|0|no)
      log "VIDRA_RECORD_FETCH is off — not fetching ${tag}'s release record. This run verifies only what the tree itself can prove."
      return 1 ;;
  esac

  # STRICT SEMVER BEFORE ANYTHING IS INTERPOLATED. The tag comes from a
  # VIDRA_*_TAG in an operator-edited env file and goes into BOTH a URL and a
  # filename, so `v1.2.3/../../evil`, `v1.2.3?ref=x` and `v1.2.3 v1.2.4` must be
  # stopped before either. Releases are only ever cut as vMAJOR.MINOR.PATCH
  # (deploy/release.sh), so nothing legitimate is excluded: a prerelease a
  # rehearsal lab deploys has no record upstream to fetch in the first place.
  #
  # `[[ =~ ]]` and not `grep -Eq '^...$'`: grep matches per LINE, so a value
  # containing a newline passes a check that looks airtight — "v1.2.3\nevil"
  # matched, and the second line went on to be interpolated. Bash's =~ anchors
  # against the whole string.
  semver_re='^v[0-9]+\.[0-9]+\.[0-9]+$'
  if [[ ! $tag =~ $semver_re ]]; then
    log "not fetching a release record: this tag is not a vMAJOR.MINOR.PATCH release tag, and only those have records."
    return 1
  fi

  # The fork/mirror knob, alongside VIDRA_IMAGE_REGISTRY/VIDRA_IMAGE_OWNER: a
  # fork publishes its own records, and an egress-filtered network mirrors them.
  base="$(env_get VIDRA_RECORD_BASE_URL "$VIDRA_RECORD_DEFAULT_BASE_URL")"
  base="${base%/}"
  # HTTPS ONLY, here as well as in curl's own --proto below. This record decides
  # what the deploy will verify, so a channel anyone on the path can rewrite is
  # worse than no record at all. Named here rather than left to a curl error, so
  # the message says which key to fix.
  case "$base" in
    https://*) ;;
    *)
      log "not fetching a release record: VIDRA_RECORD_BASE_URL is not an https:// URL, and this record decides what the deploy verifies."
      return 1 ;;
  esac
  url="$base/$tag.json"
  # Credentials in the URL are masked in EVERY line this function logs, the
  # hand-run curl included: a deploy log is read, pasted into tickets and
  # shipped to a log collector, and a token that reaches it is a token to
  # rotate. curl still receives the real URL.
  safe_url="$(printf '%s' "$url" | sed -e 's#://[^/@]*@#://***@#')"

  if [ "$base" != "${VIDRA_RECORD_DEFAULT_BASE_URL%/}" ]; then
    # Not a refusal — a mirror is exactly what VIDRA_RECORD_BASE_URL is for.
    # But the verdict below will rest on bytes from a source the operator
    # chose, not on the one that shipped the bundle, and that has to be in the
    # log beside the verdict rather than inferred from a URL.
    log "WARNING: VIDRA_RECORD_BASE_URL points at a NON-CANONICAL record source ($safe_url). Whatever this run verifies about the release mapping rests on that source, not on the repository this release was published from."
  fi

  if ! command -v curl >/dev/null 2>&1; then
    log "not fetching a release record: curl is not installed on this host. ${tag}'s pairing and digests stay unverified; install curl, or fetch $safe_url by hand onto this tree as releases/${tag}.json."
    return 1
  fi

  # Into a TEMP FILE, never straight to DEST: a truncated, oversized or HTML
  # body must not end up at the path the checker is then pointed at.
  tmp="$(mktemp "${TMPDIR:-/tmp}/vidra-record.XXXXXX" 2>/dev/null)" || tmp=''
  if [ -z "$tmp" ]; then
    log "not fetching a release record: could not create a temporary file."
    return 1
  fi

  # THE DOWNLOAD RUNS IN ITS OWN SUBSHELL so it can own a cleanup trap.
  # lib.sh is SOURCED by deploy.sh and rollback.sh, which install their own
  # EXIT traps; a `trap ... EXIT` at function scope would silently REPLACE
  # one of those. A command substitution is already a subshell, and a trap set
  # inside it is neither seen nor inherited by the caller — so Ctrl-C during
  # the curl (a preflight is exactly when someone changes their mind) removes
  # the partial download instead of leaking it into TMPDIR.
  #
  # curl flags, and why each is load-bearing:
  #   -q FIRST          ignore ~/.curlrc. A deploy host's curl config can add
  #                     --insecure, a --proxy, even another --output, and it is
  #                     not this preflight's to trust. It must precede every
  #                     other argument or the config is applied before them.
  #   --proto/--proto-redir '=https'  TLS on the first hop AND across redirects
  #   --max-redirs      a redirect chain is not a record
  #   --connect-timeout bounds a host that accepts nothing
  #   --max-time        bounds a black-holed host; this runs before anything
  #                     has changed and must never turn a deploy into a hang
  #   --max-filesize    refuses an oversized body at the wire; the byte count
  #                     below catches a chunked response that declares none
  # TWO THINGS MUST NOT APPEAR BETWEEN THE $( AND ITS ), and both cost an hour
  # to find because the gates do not catch either:
  #   * a `case` pattern written with a backslash escape. Its `)` closes the
  #     substitution, and bash then reads the remaining branches as shell
  #     source. The prefix test below is a plain parameter expansion instead.
  #   * a COMMENT CONTAINING AN APOSTROPHE. The substitution scanner does not
  #     treat comments as comments when tracking quotes, so one apostrophe in
  #     a remark opens a string that never closes. (A bare `)` in a comment is
  #     harmless; an apostrophe is not.)
  # `bash -n` passes BOTH of these on the whole file, because a later
  # apostrophe elsewhere re-balances the count, and shellcheck passes them too.
  # Only running the function fails — which is why every explanation lives out
  # here and the substitution below is kept comment-free.
  #
  # The traps expand "$tmp" INTO the trap string (shellcheck's SC2064 case,
  # deliberately): `tmp` is a `local`, and an EXIT handler runs after the
  # shell begins unwinding, when that local is already gone — under `set -u`
  # the handler would then fail and take the exit status with it.
  # shellcheck disable=SC2064
  why="$(
    trap "rm -f '$tmp'" EXIT
    trap "rm -f '$tmp'; exit 130" HUP INT TERM
    rc=0
    curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 \
         --fail --silent --show-error --location --max-redirs 3 \
         --connect-timeout 5 --max-time 10 --max-filesize "$max" \
         --output "$tmp" "$url" || rc=$?
    bytes="$(wc -c < "$tmp" | tr -d '[:space:]')"
    prefix="$(head -c 512 "$tmp" | tr -d '[:space:]')"
    if [ "$rc" -ne 0 ]; then
      printf 'curl exited %s' "$rc"
    elif [ ! -s "$tmp" ]; then
      printf 'the response was empty'
    elif [ "$bytes" -gt "$max" ]; then
      printf 'the body is %s bytes, too large for a release record (cap %s)' "$bytes" "$max"
    elif [ "${prefix#\{}" != "$prefix" ]; then
      cat "$tmp" > "$dest" || printf 'the body could not be written to %s' "$dest"
    else
      printf 'the body does not begin with a JSON object, so it is not a release record (an error page, a captive portal, or a redirect target)'
    fi
  )" || sub=$?

  # An interrupted or killed subshell prints no reason at all, so its exit
  # status is checked too — otherwise "no reason" would read as success.
  if [ -z "$why" ] && [ "$sub" -ne 0 ]; then
    why="the download ended abnormally (exit $sub)"
  fi
  if [ -z "$why" ] && [ ! -s "$dest" ]; then
    why='nothing was written'
  fi

  if [ -n "$why" ]; then
    log "WARNING: could not fetch ${tag}'s release record from $safe_url ($why). Its pairing and any digest pin on it stay UNVERIFIED, exactly as they were before this fetch existed — an absent record predicts nothing about the images. To see why by hand (credentials masked): curl -q --proto '=https' --tlsv1.2 --fail --location --max-time 10 '$safe_url'"
    return 1
  fi
  RECORD_FETCHED_FROM="$safe_url"
  bytes="$(wc -c < "$dest" | tr -d '[:space:]')"
  log "fetched ${tag}'s release record from $safe_url ($bytes bytes) — re-checking the pinned triple against it"
  return 0
}

# release_mapping_check ROOT MODE CORE USER SEARCH — hold the tag triple a run
# is about to use against releases/<tag>.json, via deploy/release-mapping.py.
# Returns 0 to continue (verified, or UNVERIFIED with the checker's WARNING
# already printed) and 1 to stop; the caller owns the die message, because
# only the caller knows what "nothing was changed" covers at its call site.
#
# THE GAP THIS CLOSES. The three VIDRA_*_TAG values are independent strings,
# and until this check nothing asked whether they had ever been released
# TOGETHER: a vidra-user tag from another release, or a core/search pairing
# never released together, was dumped, pulled, migrated and started. Tags are
# passed in already resolved by env_get (or rollback's target), so the checker
# judges exactly the triple the checkout sync and compose will use rather than
# re-deriving it with a second parser.
#
# THE TREE'S OWN RELEASE. deploy/release.sh tags this repository BEFORE any
# image exists, so a tree at tag vN (pin-release.sh's output, or the unpacked vN
# bundle) cannot contain releases/vN.json. The tags pointing at HEAD, or the
# bundle's own tag, are passed along so the checker can tell "this tree's own
# release, record not yet possible" (a WARNING) from "a release this tree knows
# nothing about" (a refusal in deploy mode). `git tag --points-at` only READS
# the checkout; a failure there just forfeits that allowance.
#
# What the tree cannot prove is then FETCHED: see the second pass at the bottom
# of this function, which downloads that record and asks the checker again. So
# the newest release is compared by tag string only on a host that cannot
# reach the record — offline, or in the window before the record PR merges,
# when it does not exist anywhere yet. That last case closes only when the
# record ships inside the release artifact.
#
# Exit 3 is the checker's UNVERIFIED code; see the header of
# deploy/release-mapping.py for the full contract.
release_mapping_check() {
  local root="$1" mode="$2" rc=0 t tags override wanted='' record_dir rc2
  # The image source goes along with the tags, resolved the same way: the
  # compose file pulls ${VIDRA_IMAGE_REGISTRY:-ghcr.io}/${VIDRA_IMAGE_OWNER:-yegamble}/<repo>,
  # and a record can only vouch for the images at ITS repository. A fork or a
  # mirror is reported UNVERIFIED, never refused.
  local -a args=(check --mode "$mode" --releases "$root/releases" --env "$ENV_FILE"
    --core "$3" --user "$4" --search "$5"
    --registry "$(env_get VIDRA_IMAGE_REGISTRY '')" --owner "$(env_get VIDRA_IMAGE_OWNER '')")
  # Named here rather than left to python3's "can't open file", which the
  # caller's message would otherwise present as a verdict about the tags.
  if [ ! -f "$root/deploy/release-mapping.py" ]; then
    printf '[release-mapping] ERROR: deploy/release-mapping.py is missing from %s, so the pinned tags cannot be checked. This tree is incomplete or mixes revisions. Take deploy/release-mapping.py and releases/ from the same revision as deploy/lib.sh.\n' "$root" >&2
    return 1
  fi
  # VIDRA_RELEASE_MAPPING=warn — the operator's override for a DEPLOY of a
  # triple no record pairs (a release whose record has not landed on this tree
  # yet, a rehearsal lab; a rollback already warns there). Read through env_get
  # so it works from the process environment and the env file alike, exactly
  # like VIDRA_SKIP_DNS_PREFLIGHT. It never reaches past the pairing: a digest
  # that contradicts a record, a tag that cannot be parsed, a broken releases/
  # and a stale bundle predict a real failure and still stop the run. An
  # unrecognised value is reported and IGNORED rather than refused: a typo then
  # neither bypasses the check silently (the normal verdict applies) nor stops
  # a rollback on its own.
  override="$(env_get VIDRA_RELEASE_MAPPING '')"
  case "$override" in
    warn)
      printf '[release-mapping] WARNING: VIDRA_RELEASE_MAPPING=warn is set — a tag triple no record pairs will WARN instead of stopping this run. A digest that contradicts a record, a tag that cannot be parsed, a broken releases/ directory and a stale bundle still stop it. Unset it once releases/ records this pairing.\n' >&2
      args+=(--unrecorded warn) ;;
    ''|refuse) ;;
    *)
      printf '[release-mapping] WARNING: VIDRA_RELEASE_MAPPING=%s is not a value this check knows (warn, or unset) and was ignored; the normal verdict applies.\n' "$override" >&2 ;;
  esac
  if is_bundle_tree "$root"; then
    args+=(--bundle-manifest "$root/vidra-bundle.manifest")
  elif command -v git >/dev/null 2>&1; then
    # `git tag --points-at` only READS the checkout. A failure (a dubious-
    # ownership refusal, a root that is not a repository) is logged rather
    # than swallowed: it forfeits the tree's-own-release allowance, and a
    # refusal that follows must read as that, not as a verdict about the
    # tags. VIDRA_RELEASE_MAPPING=warn is the way past it mid-incident.
    if tags="$(git -C "$root" tag --points-at HEAD 2>&1)"; then
      while IFS= read -r t; do
        if [ -n "$t" ]; then
          args+=(--tree-tag "$t")
        fi
      done <<EOF
$tags
EOF
    else
      log "could not read tags at HEAD ($(printf '%s' "$tags" | head -n1)); the tree's-own-release allowance is forfeited"
    fi
  fi
  python3 "$root/deploy/release-mapping.py" "${args[@]}" || rc=$?

  # THE SECOND PASS — the record this tree CANNOT carry.
  #
  # Pass 1 above is untouched, and its verdict is the FLOOR: the second pass
  # may only ever replace it with one reached using a record that actually
  # loaded. release.sh tags this repository before any image, and so any
  # digest, exists, so releases/vN.json is written after the publish and lands
  # on main in a PR — a vN tree carries records only up to v(N-1), and the
  # pairing and any digest pin on vN were compared against nothing at all.
  #
  # WHICH RELEASE TO FETCH IS THE CHECKER'S ANSWER, not a rule re-derived
  # here. `--print-missing-release` prints the newest of the three pinned tags
  # when the verdict turns on that record being absent, and nothing otherwise
  # (a recorded triple, a release older than every record, an unparseable
  # tag). The first cut of this asked for the CORE tag on rc==3 only, which
  # was wrong twice over: v0.7.4 and v0.7.5 re-released vidra-core ALONE, so
  # their triples are not uniform, pass 1 answers REFUSED (1) rather than
  # UNVERIFIED (3), and no fetch was attempted at all — the operator's only
  # route past the two newest releases was the blanket
  # VIDRA_RELEASE_MAPPING=warn override, with the proving record one GET away.
  #
  # An OLDER release-mapping.py does not know the flag, exits 2 and prints
  # nothing, so `wanted` is empty and nothing is fetched. That is the correct
  # degradation and it is not hypothetical: the beta host is a hand-patched
  # NO-GIT bundle tree, where a new lib.sh beside an older checker is a state
  # that really occurs.
  if [ "$rc" -ne 0 ]; then
    wanted="$(python3 "$root/deploy/release-mapping.py" "${args[@]}" --print-missing-release 2>/dev/null | tr -d '\r\n')" || wanted=''
  fi
  if [ -n "$wanted" ] && [ ! -f "$root/releases/$wanted.json" ]; then
    # A directory, so the file can carry the name the checker validates it by
    # (<release>.json), and one `rm -rf` cleans up every path below.
    # Same convention as the download's own temp file. A BARE `mktemp -d`
    # ignores TMPDIR on BSD — measured: with TMPDIR exported it still made the
    # directory under /var/folders — so half of this feature honoured the
    # operator's choice of scratch space and half did not.
    record_dir="$(mktemp -d "${TMPDIR:-/tmp}/vidra-record.XXXXXX" 2>/dev/null)" || record_dir=''
    if [ -z "$record_dir" ]; then
      log "could not create a temporary directory, so ${wanted}'s release record was not fetched; the verdict above stands"
    else
      # THE WHOLE SECOND PASS RUNS IN A SUBSHELL THAT OWNS THE DIRECTORY, for
      # the same reason the download owns its file: lib.sh is SOURCED, so a
      # `trap ... EXIT` at function scope would replace the caller's. Ctrl-C
      # during the re-check used to leave the directory (and the record in it)
      # behind. A plain ( ) subshell, unlike $( ), passes stdout and stderr
      # straight through, so every line below still reaches the operator live.
      #
      # THE EXIT STATUS IS A CHANNEL, AND EVERY CODE ON IT MEANS ONE THING:
      #   0    admitted, VERIFIED
      #   3    admitted, UNVERIFIED
      #   65   admitted, CONTRADICTED — the caller turns this into a stop
      #   64   keep the first pass's verdict, unchanged
      #   130  interrupted
      # anything else — only an uncatchable signal can produce it — is read as
      # "unknown", and the first pass's verdict stands.
      #
      # 65 rather than 1 because 1 is what a shell returns for ANY failure.
      # Sharing it made "the record contradicts the pins" indistinguishable
      # from "something in here broke", and the caller turned both into a
      # refusal — a stop that also blocks a rollback, for a reason that may
      # predict nothing at all.
      #
      # `st` carries the status the subshell MEANS to return, and the EXIT
      # trap exits it explicitly. That is load-bearing, not tidiness:
      # `set -euo pipefail` is in force here (deploy.sh and rollback.sh set it
      # and this file is sourced into them), and under errexit a FAILING
      # COMMAND IN AN EXIT TRAP rewrites the status to 1. Measured on bash
      # 3.2: with a cleanup that fails, intended 0, 3, 64 and 65 ALL came back
      # as 1, so an undeletable temp directory silently turned a verified
      # re-check into a refusal. `st` defaults to 64, so any incidental
      # failure — errexit, an unset variable, a missing binary — leaves the
      # first pass's verdict alone; 0, 3 and 65 are reachable only from the
      # explicit branches below, after the admission marker was found.
      (
        st=64
        # The path is expanded INTO the trap string, not referenced from it:
        # `record_dir` is a `local` and an EXIT trap runs after the shell has
        # begun unwinding, when that local is already gone — under `set -u`
        # the handler then died, which is the same fabricated refusal by
        # another route. The cleanup cannot fail the trap either: it is
        # swallowed and reported, never allowed to reach the exit status.
        # shellcheck disable=SC2064  # expanding now is the point, see above
        trap "rm -rf '$record_dir' 2>/dev/null || printf 'WARNING: the temporary directory %s could not be removed; remove it by hand.\\n' '$record_dir' >&2; exit \${st:-64}" EXIT
        trap 'st=130; exit 130' HUP INT TERM
        fetch_release_record "$wanted" "$record_dir/$wanted.json" || { st=64; exit 64; }
        log "the verdict above was reached before that record was available — the one below supersedes it"
        rc2=0
        python3 "$root/deploy/release-mapping.py" "${args[@]}" \
          --extra-record "$record_dir/$wanted.json" \
          > "$record_dir/out" 2> "$record_dir/err" || rc2=$?
        cat "$record_dir/out"
        cat "$record_dir/err" >&2
        # THE VERDICT MAY ONLY MOVE ON A RECORD THAT WAS USED. Two guards, and
        # the pass-1 verdict survives both failing:
        #   * the checker must SAY it admitted the record. The marker is printed
        #     on stdout, where no text from the fetched record can appear
        #     (record content only ever reaches warnings and errors, on stderr),
        #     so a crafted body cannot forge it.
        #   * the exit must be one this contract defines. `rc` used to be
        #     reassigned unconditionally, so argparse's exit 2 from an older
        #     checker — or any crash — fell through to `return 1` and KILLED a
        #     deploy pass 1 had allowed. A feature that can only ever ADD
        #     verification must not be able to subtract a deploy.
        if ! grep -q '^\[release-mapping\] extra-record-admitted ' "$record_dir/out"; then
          log "WARNING: the re-check ended $rc2 without using ${wanted}'s fetched record, so the verdict above stands unchanged."
          st=64
          exit 64
        fi
        case "$rc2" in
          1)
            # D4. A wrong — or forged — remote record must never trap an
            # operator mid-incident with no way out but reading this source.
            # BOTH knobs are named because one is not enough: turning the
            # fetch off falls back to the tree alone, which can never report
            # verified for a release it has no record for, and for a
            # core-only triple (v0.7.4, v0.7.5) the pairing refusal then
            # stands. Measured, not assumed.
            log "WARNING: this stop rests on the record FETCHED from $RECORD_FETCHED_FROM, not on anything in this tree. If that record is wrong, or you cannot reach a copy you trust, re-run with VIDRA_RECORD_FETCH=off. That falls back to this tree alone, which can NEVER report verified for a release the tree has no record for: a UNIFORM vN triple then continues UNVERIFIED with a warning, but a triple the tree cannot pair — a core-only release such as v0.7.4/v0.7.5 — is still REFUSED by the pairing check, and VIDRA_RELEASE_MAPPING=warn is the override that waives that check for one run. Neither knob makes this report verified."
            st=65
            exit 65 ;;
          0|3)
            log "the verdict above rests on the record fetched from $RECORD_FETCHED_FROM, not on anything in this tree"
            st="$rc2"
            exit "$rc2" ;;
          *)
            log "WARNING: the re-check with ${wanted}'s fetched record ended $rc2, which is not a verdict this check knows (an older deploy/release-mapping.py, or a crash). It was IGNORED and the verdict above stands unchanged."
            st=64
            exit 64 ;;
        esac
      )
      rc2=$?
      case "$rc2" in
        0|3) rc="$rc2" ;;
        65)
          # Admitted, and the record CONTRADICTS the pins. The only outcome
          # here that predicts the wrong bytes on disk, and the only one that
          # turns into a stop. Its own message named both escapes above.
          rc=1 ;;
        64) ;;   # the first pass's verdict stands, and it is already in `rc`
        130)
          # Interrupted before anything mutated. Stopping is the honest
          # answer: continuing would deploy on a preflight nobody finished.
          log "the release-record re-check was interrupted — nothing was changed"
          rc=1 ;;
        *)
          # Only an uncatchable signal reaches here: the EXIT trap pins every
          # other route to a code above. Whatever it was, it is not a verdict
          # about the images, so it may not become one.
          log "WARNING: the release-record re-check ended $rc2 unexpectedly, which is not one of this check's outcomes. It was IGNORED and the verdict above stands unchanged." ;;
      esac
      # Belt and braces for the one case the subshell's own trap cannot cover
      # (it was killed outright). Never allowed to affect the verdict.
      rm -rf "$record_dir" 2>/dev/null || true
    fi
  fi

  case "$rc" in
    0) return 0 ;;
    3) log "release mapping NOT verified (WARNING above) — continuing"; return 0 ;;
  esac
  return 1
}

# --- the bundled Postgres major ----------------------------------------------
#
# THE FAILURE THIS CLOSES (measured, on a lab copy of a real upgrade): a
# component release moved the bundled postgres image from major 18 to 19 inside
# vidra-core/docker-compose.yml, which the meta compose `include`s. Nothing in
# the deploy looked at it. The dump ran, the pull ran, and then step 3's
# `run --rm migrate` — which starts its dependencies and RECREATES any whose
# definition changed — replaced the postgres container with a 19 server. A
# PostgreSQL server refuses a data directory initialised by another major, so it
# crash-looped, the api answered /readyz 503, and the database stayed down until
# an operator re-created postgres from the old compose file. The 18 data was
# intact the whole time; only the image was wrong.
#
# A major change is a dump-and-restore (see "PostgreSQL major upgrades" in
# deploy/README.md), never something compose can do by recreating a container.
# So this compares the major the DATA is at with the major the rendered model
# would START, while both are still only being read.

# pg_running_major CID — the major of the data directory the running container
# is serving, or nothing.
#
# $PGDATA/PG_VERSION first: it is the data directory's own record of which major
# initialised it — the exact file a new server checks before refusing to start —
# and reading it needs no credentials. `$PGDATA` is expanded INSIDE the
# container because the official 18+ images put it in a per-major subdirectory
# (/var/lib/postgresql/18/docker); every image derived from them sets it.
# `SHOW server_version_num` is the fallback for a custom image that does not: a
# running server is necessarily the major of the data it opened, so the two
# answers cannot disagree, they only differ in what they need to work.
pg_running_major() {
  local cid="$1" v=""
  v="$(docker exec "$cid" sh -c 'cat "$PGDATA/PG_VERSION"' 2>/dev/null | tr -d '[:space:]')" || v=""
  case "$v" in ''|*[!0-9]*) v="" ;; esac
  if [ -z "$v" ]; then
    v="$(docker exec "$cid" psql -U "$(env_get POSTGRES_USER vidra)" -d "$(env_get POSTGRES_DB vidra)" -tA -c 'SHOW server_version_num' 2>/dev/null | tr -d '[:space:]')" || v=""
    case "$v" in
      ''|*[!0-9]*) v="" ;;
      *) v="$(( 10#$v / 10000 ))" ;;
    esac
  fi
  printf '%s' "$v"
}

# pg_target_image — the image the rendered model gives the postgres service.
# Prints nothing when the model has no postgres service (nothing would start
# one); exits non-zero when the model does not render or cannot be parsed.
# `config --format json` + python3 rather than grepping YAML: the image can come
# from either file in an `include`, an overlay or an interpolated variable, and
# only the render knows which one won.
pg_target_image() {
  local json
  json="$("${COMPOSE[@]}" config --format json 2>/dev/null)" || return 1
  printf '%s' "$json" | python3 -c 'import json, sys
svc = (json.load(sys.stdin).get("services") or {}).get("postgres") or {}
print(svc.get("image") or "")'
}

# pg_data_volume_name — the REAL name of the volume the model declares under the
# `postgres_data` key, from the same render. Prints nothing when the model
# declares no such volume; exits non-zero when the model does not render.
# The name is read, never assembled: it is <project>_postgres_data only until
# someone sets a project name, a `name:` or `external:` on the volume.
pg_data_volume_name() {
  local json
  json="$("${COMPOSE[@]}" config --format json 2>/dev/null)" || return 1
  printf '%s' "$json" | python3 -c 'import json, sys
vol = (json.load(sys.stdin).get("volumes") or {}).get("postgres_data") or {}
print(vol.get("name") or "")'
}

# pg_image_major IMAGE — the PostgreSQL major IMAGE would run, or nothing.
#
# The image's own PG_MAJOR first, when it is already local: every official
# postgres image sets it, and so does every custom image built FROM one, whose
# own tag (`ops/pg-custom:2.4`) is not a PostgreSQL version at all. Otherwise the
# tag, but only for a repository actually named `postgres` and only when the tag
# STARTS with a number (`19`, `19-alpine`, `19.1-bookworm`, also with a
# `@sha256:` pin after it). A floating tag (`latest`, `alpine`), a bare digest or
# any other repository yields nothing: guessing there is how a check like this
# ends up passing the one deploy it exists to stop.
pg_image_major() {
  local img="$1" m="" ref tag
  m="$(docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$img" 2>/dev/null \
        | sed -n 's/^PG_MAJOR=//p' | head -n1)" || m=""
  case "$m" in ''|*[!0-9]*) m="" ;; esac
  if [ -z "$m" ]; then
    ref="${img%%@*}"
    case "${ref##*/}" in
      postgres:*)
        tag="${ref##*:}"
        m="${tag%%[!0-9]*}"
        ;;
    esac
  fi
  printf '%s' "$m"
}

# postgres_major_check — 0: same major, or nothing to compare (logged);
# 1: the model would start a different major on this data; 2: cannot tell.
# For 1 and 2 the sentence to print is left in PG_MAJOR_FINDING; WHAT to do with
# a 2 is the caller's decision (deploy.sh refuses, rollback.sh warns).
# PG_MAJOR_UNKNOWN names WHICH unknown a 2 is — stopped, orphan-volume, running,
# render or image — because the remedies differ: `image` and `running` are an
# image that will not answer, which an operator can settle by hand (deploy.sh
# honours its override for those two only); the other three are fixed on the host.
# Needs COMPOSE and EXTERNAL_POSTGRES from vidra_compose_chain. Reads only.
#
# "NO CONTAINER" IS NOT "FIRST DEPLOY". `compose down` removes the container and
# keeps the named volume, so a host that was stopped that way has no postgres
# container and a full data directory on the OLD major. Treating that as a first
# deploy let a model naming a new major straight through, to the same crash loop
# one `down` later. So with no container the volume is looked up (by the name the
# render gives it, `docker volume inspect`, read-only): only no volume is a first
# deploy. The volume's major is deliberately NOT read here — that would mean
# running a container against it, and this function only reads.
# shellcheck disable=SC2034  # PG_MAJOR_FINDING / PG_MAJOR_UNKNOWN are the callers'.
postgres_major_check() {
  local cid running image target volume
  PG_MAJOR_FINDING=""
  PG_MAJOR_UNKNOWN=""
  if [ "${EXTERNAL_POSTGRES:-0}" -eq 1 ]; then
    log "VIDRA_EXTERNAL_POSTGRES=true — no bundled postgres here, so its major is your provider's business. Skipping the Postgres major check."
    return 0
  fi
  cid="$("${COMPOSE[@]}" ps -q postgres 2>/dev/null | head -n1)" || cid=""
  if [ -z "$cid" ]; then
    if "${COMPOSE[@]}" ps -aq postgres 2>/dev/null | grep -q .; then
      # `start`, not `up -d`: `up` reconciles the container with the model on
      # disk, i.e. recreates it from the new image — the outage this prevents.
      PG_MAJOR_UNKNOWN=stopped
      PG_MAJOR_FINDING="a postgres container exists but is not running, so the major of its data directory cannot be read. Start the EXISTING container with './deploy/compose.sh start postgres' (not 'up -d', which would recreate it from the model on disk) and re-run."
      return 2
    fi
    if ! volume="$(pg_data_volume_name)"; then
      PG_MAJOR_UNKNOWN=render
      PG_MAJOR_FINDING="there is no postgres container, and the compose model could not be rendered ('${COMPOSE[*]} config --format json' failed) to see whether a data volume was left behind."
      return 2
    fi
    if [ -n "$volume" ] && docker volume inspect "$volume" >/dev/null 2>&1; then
      PG_MAJOR_UNKNOWN=orphan-volume
      PG_MAJOR_FINDING="a postgres data volume $volume exists but there is no postgres container, so the data directory's major cannot be read. If this tree is still the release that created the volume (nothing newer unpacked or checked out), run './deploy/compose.sh up -d postgres', wait until it is healthy, and re-run; otherwise put the previous release's tree back first, then do that. (A volume left by a failed first install that holds nothing can instead be removed with 'docker volume rm $volume' — that destroys whatever it holds.)"
      return 2
    fi
    log "no postgres container and no data volume${volume:+ ($volume)} (first deploy on this host) — no data directory, nothing to compare. Skipping the Postgres major check."
    return 0
  fi
  running="$(pg_running_major "$cid")"
  if [ -z "$running" ]; then
    PG_MAJOR_UNKNOWN=running
    PG_MAJOR_FINDING="could not read the major of the RUNNING database (neither \$PGDATA/PG_VERSION nor 'SHOW server_version_num' answered in container $cid)."
    return 2
  fi
  if ! image="$(pg_target_image)"; then
    PG_MAJOR_UNKNOWN=render
    PG_MAJOR_FINDING="could not render the compose model ('${COMPOSE[*]} config --format json' failed), so the postgres image it would start is unknown."
    return 2
  fi
  if [ -z "$image" ]; then
    log "the compose model has no postgres service, so nothing would replace the running one. Skipping the Postgres major check."
    return 0
  fi
  target="$(pg_image_major "$image")"
  if [ -z "$target" ]; then
    PG_MAJOR_UNKNOWN=image
    PG_MAJOR_FINDING="the running database is PostgreSQL $running, but the major of the image the model would start ($image) cannot be determined: it is not local with a PG_MAJOR, and its tag does not name one. Run 'docker pull $image' (pulling changes nothing that is running) and re-run, so its PG_MAJOR can be read."
    return 2
  fi
  if [ "$running" = "$target" ]; then
    log "Postgres major OK: the data directory is PostgreSQL $running and the model starts $image (PostgreSQL $target)"
    return 0
  fi
  PG_MAJOR_FINDING="the database's data directory was initialised by PostgreSQL $running, but the compose model would start the postgres service from $image (PostgreSQL $target). Compose recreates postgres as soon as anything that depends on it starts (the migration one-shot is first), and a PostgreSQL $target server refuses a data directory initialised by PostgreSQL $running: it would crash-loop and the database would be DOWN — api /readyz 503 — until postgres is re-created from the old image. The data itself would be intact. A major change is a dump-and-restore, not an image bump. The tree on disk now describes PostgreSQL $target: do not run './deploy/compose.sh up' or restore.sh from it until the tree that matches the data is back — re-unpack the previous bundle, or on a git checkout check vidra-core out at the currently deployed tag (re-running deploy.sh with the previous VIDRA_*_TAG pins does that). See 'PostgreSQL major upgrades' in deploy/README.md."
  return 1
}
