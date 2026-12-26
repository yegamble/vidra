#!/usr/bin/env bash
#
# Deploy the pinned image tags from env/production.env to this host.
#
#   $EDITOR env/production.env          # bump VIDRA_CORE_TAG / _USER_TAG / _SEARCH_TAG
#   ./deploy/deploy.sh
#
# Ordering is the whole point of this script:
#
#   1. pre-deploy dump          — abort the deploy if it fails; this is the only
#                                 escape hatch for a migration that goes wrong
#   2. pull                     — fetch the images BEFORE stopping anything, so a
#                                 registry outage costs zero downtime
#   3. migrate, then            — each as a DISCRETE, exit-code-gated step. Never
#      search-migrate             let `up -d` fan them out: a migration failure
#                                 would then race the api's start and you would
#                                 be debugging a half-started stack instead of
#                                 reading one error
#   4. up -d --no-build         — the images are already local; nothing compiles
#                                 on the droplet
#   5. probe /readyz + frontend — and exit non-zero if either never comes up, so
#                                 CI/cron/the operator's shell notices
#
# Idempotent: re-running with the same tags is a no-op apart from a fresh dump.
#
# It does NOT `git pull`. Update the meta-repo checkout yourself first (compose
# files + Caddyfile), so you always know exactly which change you are shipping.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

ENV_FILE="${ENV_FILE:-env/production.env}"
BACKUP_DIR="${BACKUP_DIR:-$REPO_ROOT/backups}"
READY_TIMEOUT="${READY_TIMEOUT:-120}"
# How long to wait for the TLS EDGE specifically, which is a different question
# from "is the api up". Longer than READY_TIMEOUT because on a first deploy Caddy
# is still obtaining a certificate at this point: an ACME HTTP-01 round-trip is
# usually seconds but can take the better part of a minute, and none of it starts
# until the site is loaded — i.e. after everything READY_TIMEOUT covers.
EDGE_TIMEOUT="${EDGE_TIMEOUT:-180}"
# How many pre-deploy dumps to keep. These are separate from backup.sh's nightly
# family and are pruned by count, because their cadence is "however often you
# deploy" rather than daily.
PREDEPLOY_KEEP="${PREDEPLOY_KEEP:-10}"

# The FIRST release whose vidra-core / vidra-search images carry the embedded
# `migrate` subcommand. ADJUST THIS AT RELEASE TIME — set it to the tag actually
# cut with the embedded migrator, and never lower it afterwards.
#
# WHY IT IS A HARD GATE: docker-compose.prod.yml runs both migration one-shots
# from the SERVICE image, whose compose command is `migrate up`. An OLDER image's
# main() ignores argv completely and starts the API SERVER instead, so the
# one-shot never exits — deploy.sh's `run --rm migrate` step blocks forever, and
# `up -d` blocks on the api/search `service_completed_successfully` edges. Both
# failure modes are a hang with no error message, which is the worst kind. The
# tag comparison below turns them into a refusal before anything is touched.
# Kept identical in rollback.sh and restore.sh.
MIN_EMBEDDED_MIGRATE_TAG="v0.2.0"

log()  { printf '[deploy] %s\n' "$*"; }
die()  { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }
step() { printf '\n[deploy] ===== %s =====\n' "$*"; }

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (cp env/production.env.example env/production.env)"

# The prod overlay closes Postgres/Redis/search with the `!reset` / `!override`
# merge tags, which need Compose >= 2.24. An older Compose does not error on
# them — it IGNORES them, sequence-merges the ports, and the deploy "succeeds"
# with Postgres and Redis published on 0.0.0.0. Refuse rather than warn.
# Kept identical in rollback.sh and restore.sh.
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
    die "docker compose $v is too old. docker-compose.prod.yml uses the !reset/!override merge tags (Compose >= 2.24); an older Compose silently ignores them and leaves Postgres and Redis published on 0.0.0.0. Upgrade the docker-compose-plugin / docker-compose-v2 package before deploying."
  fi
}

# semver_ge <tag> <floor> — numeric MAJOR.MINOR.PATCH comparison of two vX.Y.Z
# tags. Exit 0 when <tag> >= <floor>, 1 when it is older, and 2 when <tag> is not
# semver-shaped at all (so the caller can say "cannot check" instead of guessing).
# A prerelease/build suffix is ignored on purpose: v0.2.0-rc1 is built from the
# v0.2.0 code and carries the same migrator, so it counts as v0.2.0 here.
# Kept identical in rollback.sh and restore.sh.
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
# MIN_EMBEDDED_MIGRATE_TAG above for what such an image does to a deploy.
# An empty tag is left alone: the compose render check reports unset image tags
# with a better message than this can (`${VIDRA_*_TAG:?}`).
# Kept identical in rollback.sh and restore.sh, apart from the closing sentence of
# the final message, which names the operation each one would have hung.
require_embedded_migrate_tag() {
  local what="$1" tag="$2" rc=0
  [ -n "$tag" ] || return 0
  semver_ge "$tag" "$MIN_EMBEDDED_MIGRATE_TAG" || rc=$?
  case "$rc" in
    0) return 0 ;;
    2) die "$what=$tag is not a vMAJOR.MINOR.PATCH tag, so it cannot be checked against the ${MIN_EMBEDDED_MIGRATE_TAG} floor. Releases are semver tags (see 'Cutting a release' in deploy/README.md). An image built before the embedded 'migrate' subcommand ignores the one-shots' 'migrate up' command and boots an API server that never exits, hanging this run with no error. Retag the release, or probe the image by hand and WATCH the output: 'docker compose -f docker-compose.yml -f docker-compose.prod.yml --env-file $ENV_FILE run --rm migrate migrate version' prints 'version=N dirty=false' on an image that has the subcommand, and starts an HTTP server you have to interrupt on one that does not" ;;
  esac
  die "$what=$tag is older than $MIN_EMBEDDED_MIGRATE_TAG, the first release whose image carries the embedded 'migrate' subcommand. docker-compose.prod.yml runs the migration one-shots from the SERVICE image with the command 'migrate up'; an older binary ignores those arguments and starts the API server instead, so the one-shot never exits and this run would HANG (on 'run --rm migrate' here, or on the api/search service_completed_successfully edges during 'up -d') rather than fail. Use $MIN_EMBEDDED_MIGRATE_TAG or newer. Going further back means also checking out that release's compose files, which drove the golang-migrate CLI container instead."
}

# THE REFERENCE-NODE FLOOR (MIN_IPFS_REFERENCE_CORE_TAG, deploy/lib.sh): with
# IPFS_REFERENCE_ENABLED=true the profile's origin and enroller run from the
# core image, so a core that cannot withdraw a video must not be started with
# the profile on. An older core either has no such subcommands (the two
# services restart forever) or enrols videos it can never take off the node
# again. It only ever stops an instance that turned the profile on; called
# after require_embedded_migrate_tag, so the tag is already semver-shaped.
require_ipfs_reference_core() {
  local tag="$1" rc=0
  is_true "$(env_get IPFS_REFERENCE_ENABLED false)" || return 0
  [ -n "$tag" ] || return 0
  local remedy="Set IPFS_REFERENCE_ENABLED=false in $ENV_FILE and deploy again (the /ipfs/* route closes when Caddy is recreated; the node's volume is kept). Nothing was changed."
  if [ -z "${MIN_IPFS_REFERENCE_CORE_TAG:-}" ]; then
    die "REFUSED: IPFS_REFERENCE_ENABLED=true, but no vidra-core release can run the reference profile yet: released cores enrol a video on the node and cannot withdraw it, so a video later made private or removed would stay readable at /ipfs/*. This tree enables the profile from the first release that can (MIN_IPFS_REFERENCE_CORE_TAG in deploy/lib.sh, empty here). $remedy"
  fi
  semver_ge "$tag" "$MIN_IPFS_REFERENCE_CORE_TAG" || rc=$?
  [ "$rc" -eq 0 ] || die "REFUSED: IPFS_REFERENCE_ENABLED=true needs vidra-core $MIN_IPFS_REFERENCE_CORE_TAG or newer, and VIDRA_CORE_TAG=$tag is older: that core cannot withdraw a video from the reference node, so one later made private or removed would stay readable at /ipfs/*. Pin a newer release (./deploy/pin-release.sh), or: $remedy"
}

# THE FIVE TLS MODES, validated once and named in one place. Every check below
# that behaves differently per topology reads $TLS_MODE, and none of them
# re-litigates which spellings exist:
#
#   acme | acme-staging   Vidra's Caddy terminates TLS, certificate from Let's
#                         Encrypt. Everything is checked: the Caddyfile, its
#                         domain, DNS, the reload and an https edge probe.
#   internal              Vidra's Caddy terminates TLS from its own CA. As above
#                         minus the DNS preflight (no ACME order is ever made).
#   external              SOMEBODY ELSE terminates TLS — an nginx/HAProxy in
#                         front, a cloud LB, a CDN. deploy/lib.sh withholds the
#                         `edge` profile, so this project has no caddy service at
#                         all: no Caddyfile to check, nothing to reload, and the
#                         domain deliberately resolves to that proxy and not to
#                         this host.
#   plain-http            Deliberate no-TLS (lab, LAN, air-gap). Caddy still
#                         runs, as a plain-HTTP site, so all of its machinery
#                         stays — but the origin may be an IP or an internal
#                         name, so the real-domain and DNS checks do not apply
#                         and the edge is probed over http.
#
# A value outside that list is REFUSED rather than defaulted: it decides whether
# this host runs a TLS edge at all, and guessing means either two edges fighting
# over :443 or none at all.
require_known_tls_mode() {
  case "$TLS_MODE" in
    acme|acme-staging|internal|external|plain-http) return 0 ;;
  esac
  die "VIDRA_TLS_MODE=$TLS_MODE is not one of: acme, acme-staging, internal, external, plain-http (see the TLS block in env/production.env.example, or re-run 'vidra setup'). This value decides whether this host terminates TLS, so it is not guessed at."
}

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

# url_host <url> — the bare hostname of a URL, with scheme, userinfo, port and
# path removed. Pure parameter expansion so it works with no external tools.
url_host() {
  local u="${1#*://}"
  u="${u%%/*}"
  u="${u##*@}"
  u="${u%%\?*}"
  # Strip the port, but not from a bracketed IPv6 literal.
  case "$u" in
    \[*\]*) u="${u%%\]*}]" ;;
    *:*)    u="${u%%:*}" ;;
  esac
  printf '%s' "$u"
}

# caddyfile_site_address <file> — the first SITE ADDRESS line, i.e. the first
# non-comment line that starts at column 0 and opens a block. Directives inside
# a block are indented (both this repo's template and `vidra setup`'s renderer
# emit tabs), and the global options block opens with a bare `{`, so those two
# are excluded structurally rather than by name.
#
# The brace is written `[{]` in the sed script, not `\{`: an ESCAPED brace opens
# an interval expression in POSIX BRE, and BSD sed (macOS) rejects the result
# outright — "RE error: invalid repetition count(s)". Verified by running this
# on both.
caddyfile_site_address() {
  grep -E '^[^[:space:]#].*[{][[:space:]]*$' "$1" 2>/dev/null \
    | head -n1 \
    | sed -e 's/[[:space:]]*[{][[:space:]]*$//' -e 's/[[:space:]]*$//'
}

# Caddy provisions a certificate for every hostname in a site block, so a
# placeholder domain means a failed ACME order and a site that serves nothing
# over TLS. Under plain-http there is no certificate to fail, but the check
# still holds: Caddy routes by site address, so a placeholder site answers for
# a hostname nobody requests and 404s the one they do. Neither of this
# function's two checks assumes TLS or a public domain — an IP or an internal
# name passes both — which is why plain-http runs it and only skips the DNS
# preflight. This now checks deploy/Caddyfile.local — the file that is actually
# mounted — and additionally that its site address agrees with PUBLIC_BASE_URL:
# a Caddyfile serving `old.example.net` while the api mints links for
# `new.example.net` is a site that answers on a hostname nothing points at.
# Only NON-comment lines are searched for placeholders: a rendered file may
# still carry the template's explanatory comments, which mention example.com on
# purpose and must not trip this forever.
#
# DELIBERATELY NOT in rollback.sh or restore.sh, unlike require_compose_version
# and require_caddyfile_local. Those two run during an incident, and refusing an
# emergency rollback over a cosmetic file check would be the wrong trade.
#
# The placeholder match is anchored on BOTH sides so a real domain that merely
# ENDS in one (myexample.com) or CONTINUES past one (video.example.company) is
# not refused, while a subdomain OF it (sub.example.com) still is — '.' is
# intentionally absent from the excluded character classes for exactly that
# reason. Must stay identical to setup.PlaceholderDomainPattern in
# vidra-core/internal/setup/caddyfile.go, which vidra doctor uses.
require_real_domain() {
  local f="$REPO_ROOT/deploy/Caddyfile.local" site addr host origin matched=0 consequence

  # The consequence of a wrong site address depends on who is issuing
  # certificates, and claiming a failed ACME order in a mode that never orders
  # one sends the operator looking for a problem that cannot exist.
  case "$TLS_MODE" in
    plain-http) consequence="Caddy routes by site address, so it would answer for the placeholder and 404 the host your lab actually requests." ;;
    *)          consequence="Caddy would order a certificate for the placeholder and fail." ;;
  esac

  [ -f "$f" ] || return 0
  if grep -vE '^[[:space:]]*#' "$f" | grep -qE '(^|[^A-Za-z0-9-])(example\.(com|org|net)|your-domain|yourdomain|YOUR_DOMAIN)([^A-Za-z0-9-]|$)'; then
    die "deploy/Caddyfile.local still contains a placeholder domain (example.com / your-domain / YOUR_DOMAIN) — replace it with your real domain, or re-run 'vidra setup' (comments may keep it). $consequence"
  fi

  site="$(caddyfile_site_address "$f")"
  [ -n "$site" ] || die "could not find a site address in deploy/Caddyfile.local — expected a line like 'vidra.example.org {' at the start of a line. Re-run 'vidra setup' to regenerate it."

  origin="$(env_get PUBLIC_BASE_URL '')"
  host="$(url_host "$origin")"
  [ -n "$host" ] || die "PUBLIC_BASE_URL is not set in $ENV_FILE, so the Caddyfile's site address cannot be checked against it. Set it to the origin this instance serves — scheme and host, no path, no trailing slash."

  # A site address line may list several addresses ("a.example.org,
  # www.example.org {"), and each may carry a scheme or a port.
  saved_IFS="$IFS"
  IFS=" ,$IFS"
  set -f
  for addr in $site; do
    set +f
    IFS="$saved_IFS"
    [ "$(url_host "$addr")" = "$host" ] || continue
    matched=1
    break
  done
  set +f
  IFS="$saved_IFS"
  [ "$matched" -eq 1 ] || die "deploy/Caddyfile.local serves '${site}' but PUBLIC_BASE_URL in $ENV_FILE is '${origin}' (host '${host}'). Caddy would answer on one hostname while the api mints links, OAuth callbacks and federation actor ids for the other. Fix whichever is wrong (re-run 'vidra setup' to regenerate the Caddyfile from PUBLIC_BASE_URL)."
}

# warn_missing_ipfs_import — a Caddyfile.local rendered before deploy/Caddyfile
# grew section 0 lacks the gateway import. That is NOT a reason to stop: it
# routes /ipfs/* to the frontend exactly as before, which is the closed state.
# But the operator who later opens the gateway would mount the snippet into a
# site that never reads it, and /ipns + /routing/v1 are not explicitly denied.
# So: WARN, name the fix, and carry on (a hygiene finding must not block a
# deploy it does not predict will fail).
warn_missing_ipfs_import() {
  local f="$REPO_ROOT/deploy/Caddyfile.local"
  [ -f "$f" ] || return 0
  grep -qE '^[[:space:]]*import[[:space:]]+/etc/caddy/ipfs-reference' "$f" && return 0
  printf '[deploy] WARNING: deploy/Caddyfile.local has no "import /etc/caddy/ipfs-reference*.caddy" line, so it predates the same-origin IPFS gateway section of deploy/Caddyfile. Nothing changes for this deploy, but /ipns/* and /routing/v1/* are not explicitly refused and the gateway can never be opened. Re-render it (hand edits to Caddyfile.local are not kept; the env file is):\n  vidra setup --template env/production.env.example --yes\n' >&2
}

# resolve_host <name> — every A record, one per line, using whatever resolver
# tool the host has. getent is the Linux default (and honours /etc/hosts, which
# a split-horizon setup may rely on); dig and host cover macOS and minimal
# images. First tool that answers wins; an empty result means "does not
# resolve", which the caller treats as fatal.
resolve_host() {
  local name="$1" out=""
  if command -v getent >/dev/null 2>&1; then
    out="$(getent ahostsv4 "$name" 2>/dev/null | awk '{print $1}' | sort -u || true)"
  fi
  if [ -z "$out" ] && command -v dig >/dev/null 2>&1; then
    out="$(dig +short +time=3 +tries=1 A "$name" 2>/dev/null | grep -E '^[0-9]+(\.[0-9]+){3}$' || true)"
  fi
  if [ -z "$out" ] && command -v host >/dev/null 2>&1; then
    out="$(host -t A -W 3 "$name" 2>/dev/null | awk '/has address/ {print $NF}' || true)"
  fi
  printf '%s' "$out"
}

# discover_public_ip — this host's address as the internet sees it. The env
# override comes first (a NAT'd or air-gapped box cannot ask), then two
# independent echo services so one being down is not a deploy blocker.
#
# The two services and their ORDER are kept identical to vidra-core's
# internal/preflight/dns.go, so `vidra doctor` and this script cannot disagree
# about what this host's address is — a mismatch there reads as a DNS problem
# and sends the operator after the wrong thing.
#
# The override is whitespace-stripped exactly like the echo replies: a trailing
# space in the env file otherwise fails the comparison below with two
# identical-looking addresses printed in the message.
discover_public_ip() {
  local ip svc
  ip="$(env_get VIDRA_PUBLIC_IP '' | tr -d '[:space:]')"
  if [ -n "$ip" ]; then
    printf '%s' "$ip"
    return 0
  fi
  for svc in https://api.ipify.org https://icanhazip.com; do
    ip="$(curl -fsS -m 5 "$svc" 2>/dev/null | tr -d '[:space:]' || true)"
    case "$ip" in
      [0-9]*.[0-9]*.[0-9]*.[0-9]*) printf '%s' "$ip"; return 0 ;;
    esac
  done
  printf ''
}

# DNS PREFLIGHT — the cheapest protection against Let's Encrypt's rate limits.
#
# Caddy orders a certificate the moment it starts, and a failed HTTP-01
# challenge counts against the "5 failures per account, hostname and hour"
# limit. The classic first-deploy story is a domain whose A record still points
# at the old host (or nowhere): five restarts later the hostname is locked out
# for an hour and the site serves nothing, with the real fix — a DNS record —
# untouched. So this runs BEFORE anything is started, and refuses.
#
# Only for the ACME modes. The other three never make an ACME order from this
# host — `internal` issues from Caddy's own CA, `external` has no Caddy at all,
# and `plain-http` has no TLS to certify — so DNS is irrelevant to all of them,
# and for two of them the record legitimately does NOT point here.
#
# The mode itself is validated by require_known_tls_mode above, not here: this
# check is one of several that branch on it, and five copies of the same
# vocabulary is five chances for them to disagree about what a mode means.
should_skip_dns_preflight() {
  local mode
  mode="$(env_get VIDRA_TLS_MODE acme)"
  case "$mode" in
    acme|acme-staging) ;;
    internal)
      log "VIDRA_TLS_MODE=internal — Caddy issues from its own CA, skipping the DNS preflight"
      return 0
      ;;
    external)
      log "VIDRA_TLS_MODE=external — TLS terminates in your proxy, not here, so no ACME order is ever made from this host and the domain is EXPECTED to resolve to that proxy rather than to this box. Skipping the DNS preflight."
      return 0
      ;;
    plain-http)
      log "VIDRA_TLS_MODE=plain-http — no TLS, no ACME, and the origin may be an IP or an internal name. Skipping the DNS preflight."
      return 0
      ;;
    *)
      die "VIDRA_TLS_MODE=$mode is not one of: acme, acme-staging, internal, external, plain-http (see env/production.env.example)"
      ;;
  esac

  # Read through env_get, not straight off the process env: env/production.env
  # documents this key right next to VIDRA_PUBLIC_IP, and `vidra doctor` honours
  # both places — so an operator who sets it in the FILE (which is what the
  # template shows) had it silently ignored here while doctor reported it as
  # active. env_get still gives the process env precedence, so
  # `VIDRA_SKIP_DNS_PREFLIGHT=1 ./deploy/deploy.sh` is unchanged.
  case "$(env_get VIDRA_SKIP_DNS_PREFLIGHT 0)" in
    ""|0|false|no) ;;
    *)
      printf '[deploy] WARNING: VIDRA_SKIP_DNS_PREFLIGHT is set — NOT checking that the domain resolves here. A wrong A record now costs a Let'"'"'s Encrypt rate-limit lockout (5 failed authorisations per hostname per hour) instead of one refusal.\n' >&2
      return 0
      ;;
  esac

  return 1
}

require_dns_points_here() {
  local host resolved ip
  if should_skip_dns_preflight; then
    return 0
  fi

  host="$(url_host "$(env_get PUBLIC_BASE_URL '')")"
  [ -n "$host" ] || die "PUBLIC_BASE_URL is not set in $ENV_FILE — the DNS preflight has no hostname to check. Set it, or set VIDRA_TLS_MODE=internal if this instance is not on a public domain."

  resolved="$(resolve_host "$host")"
  [ -n "$resolved" ] || die "$host does not resolve (no A record). Caddy would immediately fail an ACME order for it and burn Let's Encrypt rate limit. Create the A record pointing at this host, wait for it to propagate, and re-run. To deploy anyway: VIDRA_SKIP_DNS_PREFLIGHT=1 ./deploy/deploy.sh (or VIDRA_TLS_MODE=internal for a private instance)."

  ip="$(discover_public_ip)"
  if [ -z "$ip" ]; then
    printf '[deploy] WARNING: %s resolves to [%s] but this host'"'"'s public IP could not be determined (no VIDRA_PUBLIC_IP, and neither IP echo service answered). Continuing WITHOUT the match check — if that record does not point here, the ACME order will fail.\n' \
      "$host" "$(printf '%s' "$resolved" | tr '\n' ' ' | sed 's/ *$//')" >&2
    return 0
  fi

  if printf '%s\n' "$resolved" | grep -qxF "$ip"; then
    log "DNS OK: $host -> $ip (this host)"
    return 0
  fi

  die "$host resolves to [$(printf '%s' "$resolved" | tr '\n' ' ' | sed 's/ *$//')] but this host is $ip. Caddy would fail the HTTP-01 challenge (the CA connects to whatever the A record names) and burn Let's Encrypt rate limit. Point the A record at $ip and wait for the TTL to expire, or — if this box really is behind a proxy/NAT — set VIDRA_PUBLIC_IP to the address the record uses. VIDRA_SKIP_DNS_PREFLIGHT=1 skips this check entirely."
}

# env_get, is_true and the compose chain live in deploy/lib.sh — every script
# that addresses the running stack must assemble the SAME project. Sourced here,
# after log/die and ENV_FILE, which is the contract lib.sh documents. The
# functions defined above call env_get, but none of them RUNS before this line.
# shellcheck source=deploy/lib.sh
. "$REPO_ROOT/deploy/lib.sh"

step "0/6 pre-flight"
command -v python3 >/dev/null 2>&1 || die "Python 3 is required for checkout preflight; install python3 before deploying"
python3 "$REPO_ROOT/deploy/checkout-hygiene.py" check "$REPO_ROOT" || die "checkout hygiene preflight failed"
vidra_maintenance_lock "$REPO_ROOT"

PGUSER="$(env_get POSTGRES_USER vidra)"
PGDB="$(env_get POSTGRES_DB vidra)"
HTTP_PORT="$(env_get HTTP_PORT 8080)"
FRONTEND_PORT="$(env_get FRONTEND_PORT 3000)"
# Read ONCE, into a global every step below branches on — and with the same
# default (`acme`) deploy/lib.sh's edge_profile() uses, so "does this project
# contain a caddy service" and "does this script check the Caddyfile" can never
# answer differently.
TLS_MODE="$(env_get VIDRA_TLS_MODE acme)"

# Sets COMPOSE, EXTERNAL_POSTGRES and EXTERNAL_REDIS.
vidra_compose_chain refuse

require_compose_version
require_known_tls_mode
# Order matters: the mounted Caddyfile must EXIST before it can be checked for a
# real domain, and the domain must be trustworthy before it is looked up.
#
# Which of the three run at all is the mode's business, and every skip is
# PRINTED. A silently skipped safety check is worse than one that never existed:
# the operator keeps believing it ran.
case "$TLS_MODE" in
  external)
    log "VIDRA_TLS_MODE=external — your proxy/LB/CDN terminates TLS, so this project has NO caddy service (deploy/lib.sh withholds the 'edge' profile). SKIPPING: the deploy/Caddyfile.local check, its domain check and the DNS preflight. The edge configuration, its certificate and its routing are yours; deploy/nginx-external.conf.example is the reference server block."
    ;;
  plain-http)
    require_caddyfile_local
    require_real_domain
    warn_missing_ipfs_import
    log "VIDRA_TLS_MODE=plain-http — Caddy serves this instance over PLAIN HTTP, so SKIPPING the DNS preflight only: a lab/LAN origin is legitimately an IP or an internal name, and neither has an A record pointing at a public address. The Caddyfile checks above still ran — a site address that disagrees with PUBLIC_BASE_URL breaks a lab exactly as it breaks a public site, and is the likeliest way a hand-edited lab config goes wrong. There is no certificate and no transport encryption on this deployment."
    ;;
  *)
    require_caddyfile_local
    require_real_domain
    warn_missing_ipfs_import
    require_dns_points_here
    ;;
esac
# The malware scanner and the profile that STARTS it are one decision, and
# nothing else checks that they agree.
#
# Since scanning became derived from CLAMAV_ADDR (vidra-core #201), an address
# pointing at the bundled `clamav` service with the `scan` profile NOT selected
# is a deployment that boots fine and then refuses every upload, URL import,
# poster, avatar, banner, caption and DM attachment with 503 / a safety-scan
# rejection — because MALWARE_SCAN_MODE=fail-closed cannot reach a container
# that was never started. Health probes pass. Nothing in the logs says "profile".
#
# `vidra setup --scan=false` produces exactly this pair: it drops `scan` from
# VIDRA_COMPOSE_PROFILES and leaves CLAMAV_ADDR alone (verified against the
# engine). So does hand-editing either line. This refuses at pre-flight instead,
# where it costs a message rather than a silent outage.
#
# Only the BUNDLED service name is checked: an external clamd is the operator's
# own host and this project neither starts nor can verify it.
require_scanner_profile() {
  local addr host profiles
  addr="$(env_get CLAMAV_ADDR '')"
  [ -n "$addr" ] || return 0
  host="${addr%%:*}"
  [ "$host" = "clamav" ] || return 0   # external clamd — not ours to check
  profiles=" $(env_get VIDRA_COMPOSE_PROFILES 'core frontend') $(env_get EXTRA_COMPOSE_PROFILES '') "
  case "$profiles" in
    *" scan "*) return 0 ;;
  esac
  die "CLAMAV_ADDR=$addr names the BUNDLED clamav service, but 'scan' is in neither VIDRA_COMPOSE_PROFILES nor EXTRA_COMPOSE_PROFILES, so nothing will start that container. With MALWARE_SCAN_MODE=$(env_get MALWARE_SCAN_MODE 'fail-closed') the api would come up healthy and then refuse every upload and import it cannot scan. Fix ONE of: add 'scan' to VIDRA_COMPOSE_PROFILES in $ENV_FILE; point CLAMAV_ADDR at an external clamd; or unset CLAMAV_ADDR and set MALWARE_SCAN_MODE=disabled to run unscanned on purpose."
}
require_scanner_profile

# Before the checkout loop below moves anything: a tag that predates the embedded
# migrator would hang step 3/6 instead of failing it.
#
# A core/search DIGEST PIN (`v0.6.4@sha256:...`) dies HERE: semver_ge cannot
# parse it, so it never reaches the release-mapping digest comparison below.
# That is deliberate for now — the checkout sync would otherwise run
# `git checkout "v0.6.4@sha256:..."` on the nested repos. Only VIDRA_USER_TAG
# (no migrator, no checkout on a bundle tree) reaches the digest comparison.
require_embedded_migrate_tag VIDRA_CORE_TAG   "$(env_get VIDRA_CORE_TAG '')"
require_embedded_migrate_tag VIDRA_SEARCH_TAG "$(env_get VIDRA_SEARCH_TAG '')"
require_ipfs_reference_core "$(env_get VIDRA_CORE_TAG '')"
log "compose $(docker compose version --short), VIDRA_TLS_MODE=$TLS_MODE serving $(url_host "$(env_get PUBLIC_BASE_URL '')"), migrator tags >= $MIN_EMBEDDED_MIGRATE_TAG"

# THE RELEASE MAPPING, and why it sits HERE: after the tag-shape gates above,
# and before the checkout sync below moves a single file. Everything after this
# line changes something (nested checkouts, a dump, pulled images, the schema,
# running containers), so a triple nobody released must stop at this point.
#
# The failure it closes: three VIDRA_*_TAG values that are each a real release
# but were never released TOGETHER (a vidra-user tag from another release, a
# core/search pairing no release shipped). Every check above passes them, and
# the stack comes up healthy with a frontend, core API and search schema nobody
# verified as a set. releases/<tag>.json records the pairings that were
# released; deploy/release-mapping.py (via release_mapping_check in lib.sh)
# holds this triple against them, plus any pinned digests and, on a bundle
# tree, the manifest's tag and schema version the ledger assertion in step 3
# trusts.
#
# `declare -F` first: a tree whose lib.sh predates this function (a released
# bundle with only deploy.sh replaced) would otherwise exit 127 with a message
# blaming the tags.
#
# THE NEWEST RELEASE cannot have its record IN THIS TREE: release.sh tags this
# repository before any image, and so any digest, exists. That covers the
# tree's own release at tag vN, the vN bundle, and vN deployed from main by a
# fresh `install.sh --git` or a rehearsal lab — and it covers BOTH shapes a
# release takes, the uniform triple and the core-only one v0.7.4 and v0.7.5
# actually shipped (core vN with the previous user and search).
#
# lib.sh therefore fetches that record over https, still inside this preflight
# — before the checkout sync, the dump, the pull and the migrations — and
# re-checks the triple against it; a record that contradicts a pinned digest
# stops the deploy like any other, and says so naming VIDRA_RECORD_FETCH=off.
# A fetch that fails leaves the verdict it already had, so a refusal stays a
# refusal and an unverified run stays unverified: this can only ever ADD
# verification. Two cases therefore remain unverified and only WARN, because
# nothing can reach the record in either: an airgapped host
# (VIDRA_RECORD_FETCH=off, no route, no curl), and the window between a release
# publishing and its record PR merging, when the record does not exist
# anywhere. The second closes when the record ships inside the release
# artifact. A MIXED triple no record pairs is refused, fetch or no fetch.
# VIDRA_RELEASE_MAPPING=warn (env file or environment, like
# VIDRA_SKIP_DNS_PREFLIGHT) turns that one refusal into a WARNING naming what
# was skipped; it cannot reach an unparseable tag, a broken releases/, a digest
# that contradicts a record or a stale bundle, all of which predict a failure.
declare -F release_mapping_check >/dev/null \
  || die "deploy/lib.sh does not define release_mapping_check, so it is from an older revision than this deploy.sh. Nothing was changed. Take deploy/lib.sh, deploy/release-mapping.py and releases/ from the same revision as this script."
release_mapping_check "$REPO_ROOT" deploy \
  "$(env_get VIDRA_CORE_TAG '')" "$(env_get VIDRA_USER_TAG '')" "$(env_get VIDRA_SEARCH_TAG '')" \
  || die "the release mapping preflight stopped this deploy (findings above). Nothing was synced, dumped, pulled, migrated or restarted; the running stack is untouched."

# THE CHECKOUT SYNC, AND THE ONE TREE THAT HAS NOTHING TO SYNC.
#
# An unpacked release bundle carries vidra-core/docker-compose.yml and the files
# the model bind-mounts, at the same relative paths a checkout has them — and no
# .git anywhere, on purpose. Every file in it came out of one tarball built from
# one tag, so there is no drift for this loop to correct and no remote to fetch
# from; the images are pinned by the VIDRA_*_TAG values in the env file exactly
# as they are on a checkout. Running the loop would just die on the missing .git.
#
# A git checkout keeps today's behaviour to the letter. A tree that is NEITHER
# still reaches the refusal below: an unidentifiable copy of a deployment tree is
# not something to deploy from silently.
if is_bundle_tree "$REPO_ROOT"; then
  log "vidra-bundle.manifest is present and vidra-core is not a git checkout, so this tree was UNPACKED from the $(bundle_manifest_get "$REPO_ROOT" tag '(unknown)') bundle rather than cloned. Skipping the component checkout sync: there is nothing here to fetch or move, and the images are pinned by the VIDRA_*_TAG values in $ENV_FILE just as they are on a checkout."
else
  for repo in vidra-core vidra-search vidra-user; do
    [ -e "$repo" ] || continue
    [ -d "$repo/.git" ] || die "$repo exists but is not a git checkout"
    case "$repo" in
      vidra-core)   tag="$(env_get VIDRA_CORE_TAG '?')" ;;
      vidra-search) tag="$(env_get VIDRA_SEARCH_TAG '?')" ;;
      vidra-user)   tag="$(env_get VIDRA_USER_TAG '?')" ;;
    esac
    [ "$tag" != "?" ] || continue
    log "syncing $repo to $tag"
    # --force: without it git refuses to move a tag the host already has, so a
    # tag re-pointed upstream (e.g. after a history rewrite) would silently pin
    # the STALE object forever. Kept identical in rollback.sh.
    git -C "$repo" fetch --tags --force --quiet || die "git fetch failed in $repo"
    git -C "$repo" checkout --detach --quiet "$tag" || die "failed to checkout tag $tag in $repo"
  done
fi

# The render check catches every `${VAR:?}` reference in the chain BEFORE
# anything is touched. Those are, exhaustively: JWT_SECRET (asserted by
# docker-compose.prod.yml's api environment), REDIS_PASSWORD (asserted by the
# redis command, its healthcheck, and both REDIS_URL rewrites),
# POSTGRES_PASSWORD (asserted by the overlay's postgres environment) and the
# three VIDRA_*_TAG image tags. `:?` fails on an EMPTY value as well as an unset one,
# which is what makes it catch the shipped `JWT_SECRET=` blank in an env file
# that was copied but never edited.
if [ "$LOCAL_ATPROTO_PDS" = 1 ]; then
  python3 "$REPO_ROOT/deploy/atproto-pds.py" --prepare "$REPO_ROOT/env/atproto-pds.env"
fi
"${COMPOSE[@]}" config -q || die "compose config is invalid — fix $ENV_FILE and retry"
if is_true "$(env_get VIDRA_SOURCE_BUILD false)"; then
  python3 "$REPO_ROOT/deploy/source-update.py" verify || die "source image verification failed before the database dump"
fi

# THE BUNDLED POSTGRES MAJOR (postgres_major_check in deploy/lib.sh has the
# measured failure). HERE, and not earlier: the checkout sync above is what
# brings in the new vidra-core/docker-compose.yml, so only now does the rendered
# model name the image step 3 would start. And not later: from step 1 on things
# change, and step 3's `run --rm migrate` is what recreates postgres.
#
# A MISMATCH always refuses — it predicts a database outage, and there is no
# override for that. An UNKNOWN target major also refuses by default, which is
# a choice, so here is why. The usual cause is an image that is not local yet
# (a new tag, a digest pin, a custom image) and the remedy costs one
# `docker pull` that changes nothing running; the failure it would otherwise
# wave through is the outage above. A deploy is the moment to fix the host.
# VIDRA_POSTGRES_MAJOR_CHECK=warn (env file or environment) turns ONLY the
# unknown case into a WARNING, for a custom image with no PG_MAJOR whose major
# the operator has checked by hand. It is honoured, and offered, only where the
# thing that would not answer is an IMAGE (PG_MAJOR_UNKNOWN=image, or =running
# for a server that exposes neither PG_VERSION nor psql): there a human can
# settle it and the script cannot. A stopped container, a data volume with no
# container, or a model that will not render each have a remedy on the host,
# named in the finding — and an operator who set `warn` once for a custom image
# must not find it has also waved through a deploy onto a data directory nobody
# read. rollback.sh warns on every unknown instead: it runs mid-incident, and a
# lint must not decide how long an outage lasts.
#
# IT RUNS TWICE: `preflight` here, and `after-pull` between steps 2 and 3. The
# target major is read from the LOCAL image's PG_MAJOR when there is one, and
# pre-flight is before the pull — so a floating or re-used tag (`postgres:latest`,
# a rebuilt custom tag) passes pre-flight on the image the host already had and
# the pull then brings a different major. The second pass reads the image that
# step 3 will actually start. Nothing is reordered for it: the pull changes
# nothing that is running, and the gate only reads. The two passes differ only in
# the sentence saying what has happened so far, because that sentence must be
# true where it is printed.
#
# `declare -F` first, as for release_mapping_check above: a lib.sh older than
# this script would otherwise exit 127 with a message blaming Postgres.
require_postgres_major() {
  local phase="${1:-preflight}" rc=0 sofar overridable=0 override=""
  declare -F postgres_major_check >/dev/null \
    || die "deploy/lib.sh does not define postgres_major_check, so it is from an older revision than this deploy.sh. Nothing was changed. Take deploy/lib.sh from the same revision as this script."
  postgres_major_check || rc=$?
  [ "$rc" -ne 0 ] || return 0
  if [ "$phase" = after-pull ]; then
    sofar="The images were pulled, but nothing was recreated or restarted; the running stack is untouched."
    [ -z "${DUMP:-}" ] || sofar="The pre-deploy dump was taken ($DUMP) and the images were pulled, but nothing was recreated or restarted; the running stack is untouched."
    [ "$rc" -ne 1 ] || die "REFUSING TO MIGRATE: the image the pull brought runs a different major than the data directory. ${PG_MAJOR_FINDING} ${sofar}"
  else
    sofar="Nothing was dumped, pulled, recreated or restarted; the running stack is untouched."
    [ "$rc" -ne 1 ] || die "REFUSING TO DEPLOY: ${PG_MAJOR_FINDING} ${sofar}"
  fi
  case "${PG_MAJOR_UNKNOWN:-}" in image|running) overridable=1 ;; esac
  if [ "$overridable" -eq 1 ]; then
    if [ "$(env_get VIDRA_POSTGRES_MAJOR_CHECK fail)" = warn ]; then
      printf '[deploy] WARNING: VIDRA_POSTGRES_MAJOR_CHECK=warn — the Postgres major was NOT checked: %s If the model starts a different major than the data directory is at, step 3 will take the database down.\n' "$PG_MAJOR_FINDING" >&2
      return 0
    fi
    override=" If you have confirmed by hand that the image runs the same PostgreSQL major as the data directory, VIDRA_POSTGRES_MAJOR_CHECK=warn proceeds without this check."
  fi
  die "the Postgres major could not be checked: ${PG_MAJOR_FINDING} ${sofar}${override} See 'PostgreSQL major upgrades' in deploy/README.md."
}
require_postgres_major preflight
log "tags: core=$(env_get VIDRA_CORE_TAG '?') user=$(env_get VIDRA_USER_TAG '?') search=$(env_get VIDRA_SEARCH_TAG '?')"

step "1/6 pre-deploy database dump"
(umask 077; mkdir -p "$BACKUP_DIR")
PG_CID=""
FIRST_DEPLOY=0
if [ "$EXTERNAL_POSTGRES" -eq 0 ]; then
  PG_CID="$("${COMPOSE[@]}" ps -q postgres || true)"
fi
if [ "$EXTERNAL_POSTGRES" -eq 1 ]; then
  # There is no bundled container to pg_dump, and dumping a managed database
  # from here is deliberately not implemented (deploy/backup.sh refuses for the
  # same reason). This is the one safety net this script otherwise always has,
  # so it is a warning on stderr rather than a log line nobody reads.
  printf '[deploy] WARNING: VIDRA_EXTERNAL_POSTGRES=true — NO pre-deploy dump was taken. Take a snapshot / set a point-in-time-recovery marker with your database provider BEFORE continuing; a migration that goes wrong has no local escape hatch on this host.\n' >&2
elif [ -z "$PG_CID" ]; then
  # First deploy on a fresh host: there is no database to dump yet. Any other
  # time, a stopped postgres means something is already wrong — do not deploy
  # on top of it blind.
  if "${COMPOSE[@]}" ps -aq postgres | grep -q .; then
    die "postgres exists but is not running — start it and retry, or investigate before deploying"
  fi
  log "no postgres container yet (first deploy on this host) — skipping pre-deploy dump"
  FIRST_DEPLOY=1
else
  DUMP="$BACKUP_DIR/pre-deploy-$(date -u +%FT%H%M%S).dump.gz"
  (
    # Both the archive and its decompressed verification copy contain account data.
    # Use a fresh directory so a retry cannot reopen an older, less private file.
    umask 077
    staging=$(mktemp -d "$BACKUP_DIR/.pre-deploy.XXXXXXXX")
    trap 'rm -f -- "$staging/dump.gz" "$staging/verify" && rmdir -- "$staging"' EXIT
    docker exec -i "$PG_CID" pg_dump -U "$PGUSER" -Fc "$PGDB" | gzip -c > "$staging/dump.gz"
    # pg_restore -l can finish before a pipe writer. A file avoids SIGPIPE on large dumps.
    gzip -dc "$staging/dump.gz" > "$staging/verify" \
      || die "could not decompress the pre-deploy dump for verification"
    docker exec -i "$PG_CID" pg_restore -l < "$staging/verify" > /dev/null \
      || die "pre-deploy dump failed its integrity check — NOT deploying"
    mv -- "$staging/dump.gz" "$DUMP"
  )
  log "wrote $DUMP ($(du -h "$DUMP" | cut -f1))"

  # Prune by count, newest first.
  # shellcheck disable=SC2012  # ls is deliberate: these names are generated a few
  # lines above (pre-deploy-<UTC stamp>.dump.gz), so `sort -r` on them is exactly
  # reverse-chronological without needing GNU find's -printf.
  ls -1 "$BACKUP_DIR"/pre-deploy-*.dump.gz 2>/dev/null | sort -r | tail -n "+$((PREDEPLOY_KEEP + 1))" \
    | while IFS= read -r old; do log "pruning $(basename "$old")"; rm -f -- "$old"; done
fi

step "2/6 pull images"
"${COMPOSE[@]}" pull || die "pull failed — the tags in $ENV_FILE may not exist in GHCR yet, or the host needs 'docker login ghcr.io'"

# The Postgres major again, now against the images the pull brought (the comment
# on require_postgres_major has the stale-local-image case this closes). Still
# before step 3, whose migrator run is the first thing that recreates postgres.
require_postgres_major after-pull

step "3/6 migrations"
# Two separate ledgers, two separate gates. The search migrator writes
# vidra_search_migrations; core writes schema_migrations. Either can go dirty
# independently — see "Migration failed mid-deploy" in deploy/README.md.
#
# Both `run --rm` calls below deliberately pass NO command: each service's
# compose `command:` is `migrate up` on that service's OWN release image (the
# migrations are compiled into the api and search binaries — no golang-migrate
# CLI container, no bind-mounted migrations directory), and the image is pinned
# from the same VIDRA_*_TAG as the running service by docker-compose.prod.yml.
# Overriding the command here would silently change WHICH migrator runs, so the
# gate stays "the service binary's own exit code".
#
# WHAT IS SERVING AFTER A FAILED MIGRATOR IS LOOKED UP, NOT ASSUMED. `run` starts
# the one-shot's dependencies and recreates any whose definition changed, so a
# failed migrate can mean postgres itself was just replaced and is crash-looping
# (the measured case: a new postgres major on old data). This used to print "the
# previous release is still serving" unconditionally — while /readyz was 503.
# And it says "the api and frontend were NOT restarted", never "the stack": the
# same run may have recreated a postgres that then came up healthy, and that is a
# restart of part of the stack.
migration_failure_status() {
  local cid="" state=""
  if [ "${EXTERNAL_POSTGRES:-0}" -eq 1 ]; then
    printf 'The api and frontend were NOT restarted, so the previous release is still serving against your external database.'
    return 0
  fi
  cid="$("${COMPOSE[@]}" ps -aq postgres 2>/dev/null | head -n1)" || cid=""
  [ -z "$cid" ] || state="$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$cid" 2>/dev/null)" || state=""
  case "$state" in
    "running healthy"|"running ")
      printf 'The api and frontend were NOT restarted and postgres is running and healthy; the previous release is still serving.'
      ;;
    *)
      printf 'The api and frontend were NOT restarted, BUT THE DATABASE IS DOWN: the postgres container is %s, so the site is not serving (expect /readyz 503). Running the migrator recreates postgres when its definition changed — a new image (for example a new PostgreSQL major on an old data directory, see '"'PostgreSQL major upgrades'"' in deploy/README.md) lands here. See why: %s logs --tail=100 postgres' \
        "${state:-missing}" "${COMPOSE[*]}"
      ;;
  esac
}

log "core schema (schema_migrations)"
# `|| mrc=$?` rather than `if ! ...` so the real migrator exit code survives
# (inside `if ! cmd`, $? is the status of the negation, i.e. always 0).
mrc=0; "${COMPOSE[@]}" run --rm migrate || mrc=$?
[ "$mrc" -eq 0 ] || die "CORE MIGRATION FAILED (exit $mrc). $(migration_failure_status) See 'Migration failed mid-deploy' in deploy/README.md."

if [ "$EXTERNAL_POSTGRES" -eq 1 ]; then
  # The independent ledger read below is a `docker exec` into the bundled
  # postgres container, which does not exist here. The migrator's own exit code
  # (checked above) remains the gate; what is lost is only the second opinion.
  # Reproduce it by hand against the managed instance if you want it:
  #   psql "$DATABASE_URL" -c 'SELECT version, dirty FROM schema_migrations;'
  log "external Postgres — skipping the independent schema_migrations read (no bundled container to exec into)"
else
  PG_CID="$("${COMPOSE[@]}" ps -q postgres || true)"
  [ -n "$PG_CID" ] || die "postgres container missing during migration verification"
  # The expected version still comes from the FILENAMES in the vidra-core checkout,
  # which the pre-flight above pinned to VIDRA_CORE_TAG — the same tag the api
  # image (and therefore its embedded copy of these files) was built from, so the
  # two agree by construction. This is an independent second opinion on purpose:
  # reading it out of the migrator would only prove the migrator agrees with itself.
  #
  # A BUNDLE HAS NO MIGRATIONS DIRECTORY — it ships neither the SQL nor a git
  # checkout, because the migrations are compiled into the images and shipping a
  # second copy of them would invite exactly the drift this check exists to catch.
  # So the value comes from vidra-bundle.manifest, where make-bundle.sh wrote it
  # using this same pipeline against the core checkout the release was built
  # from. It is still an independent opinion: it was computed from the FILENAMES
  # at build time, not read out of the binary that is about to claim a version.
  # The zero-padding is preserved on both paths and `10#` is applied to both, so
  # `0104` and `0104` compare as 104 either way.
  if is_bundle_tree "$REPO_ROOT"; then
    expected_version="$(bundle_manifest_get "$REPO_ROOT" core_schema_version '')"
    [ -n "$expected_version" ] \
      || die "vidra-bundle.manifest has no core_schema_version, so the migrator's ledger cannot be checked against anything. The manifest is generated by deploy/make-bundle.sh and is not meant to be edited; re-download the $(bundle_manifest_get "$REPO_ROOT" tag 'release') bundle rather than hand-writing a value this check would then simply agree with."
    case "$expected_version" in
      ''|*[!0-9]*) die "vidra-bundle.manifest's core_schema_version is '$expected_version', which is not a migration number. Re-download the bundle." ;;
    esac
    log "expected core schema $expected_version (from vidra-bundle.manifest — this tree has no migrations directory)"
  else
    # shellcheck disable=SC2012  # ls is deliberate: filenames are numeric by construction, and sort -n works correctly.
    expected_version="$(ls -1 vidra-core/migrations/*.up.sql 2>/dev/null | awk -F/ '{print $NF}' | awk -F_ '{print $1}' | sort -n | tail -1)"
    [ -n "$expected_version" ] || die "failed to determine expected core migration version"
  fi
  expected_version_int="$((10#$expected_version))"

  ledger="$(docker exec -i "$PG_CID" psql -U "$PGUSER" -d "$PGDB" -t -c "SELECT version, dirty FROM schema_migrations LIMIT 1;" 2>/dev/null | tr -d ' ')"
  [ -n "$ledger" ] || die "could not read schema_migrations ledger"
  db_version="${ledger%|*}"
  db_dirty="${ledger#*|}"

  if [ "$db_dirty" = "t" ] || [ "$db_dirty" = "true" ]; then
    die "schema_migrations is DIRTY after migrate step. See 'Migration failed mid-deploy' in deploy/README.md."
  fi
  if [ "$db_version" != "$expected_version_int" ]; then
    die "schema_migrations version mismatch: expected $expected_version_int, found $db_version. The stack has NOT been restarted."
  fi
  log "core schema OK (version $db_version)"
fi

log "search schema (vidra_search_migrations)"
src=0; "${COMPOSE[@]}" run --rm search-migrate || src=$?
[ "$src" -eq 0 ] || die "SEARCH MIGRATION FAILED (exit $src). $(migration_failure_status) See 'Migration failed mid-deploy' in deploy/README.md."

step "4/6 start"
# --no-build is a guarantee, not an optimisation: the base compose file still
# carries the dev `build:` sections, and a droplet that starts compiling Go or
# running `next build` will run out of memory rather than deploy.
"${COMPOSE[@]}" up -d --no-build

step "5/6 reload Caddy"
# THE GAP THIS CLOSES: deploy/Caddyfile.local is a BIND MOUNT. Editing it (by
# hand, or by re-running `vidra setup`) changes the file the running container
# already has open, and `up -d` sees no change to the caddy service — same
# image, same config, same volumes — so it does not recreate it and the old
# configuration keeps serving. Nothing about that is visible in the deploy
# output, which is what makes it worth an explicit step.
#
# `caddy reload` is a graceful, zero-downtime config swap through the local
# admin API; on a config the running Caddy already has, it is a no-op.
#
# The retry loop is for the OTHER order of events: on a first deploy (or after
# `down`), the container was created seconds ago by the `up -d` above and its
# admin endpoint is not listening yet. Five attempts at 2s covers that without
# turning a wedged Caddy into a five-minute wait.
#
# Exhausting those five attempts is FATAL. It used to be a warning, on the
# reasoning that the stack was up and the previous config was still serving —
# but that reasoning does not survive the two cases that actually produce this
# failure. On a FIRST deploy there is no previous config: caddy is not running
# at all (or is crash-looping on a Caddyfile.local it cannot adapt), and the
# site is down. On a subsequent deploy it means the edge is still routing the
# PREVIOUS release's configuration while the operator's shell reported success.
# Both are exactly the "green deploy, dead site" outcome this script exists to
# prevent, and neither is visible in the loopback probes below — they connect
# to api and frontend directly, behind Caddy.
reload_caddy() {
  local attempt mounted host_site=/etc/caddy/Caddyfile wrapper stale snippet_src
  if [ "${LOCAL_ATPROTO_PDS:-0}" = 1 ]; then host_site=/etc/caddy/vidra-site; fi
  # Which file feeds the gateway snippet is the compose model's call (the
  # closed form today; a profile may mount the open one), so read the source
  # the RENDERED model names rather than hard-coding one: comparing against
  # the wrong file would recreate Caddy on every deploy. Empty = not mounted.
  snippet_src="$("${COMPOSE[@]}" config --format json caddy 2>/dev/null | python3 -c '
import json, sys
vols = json.load(sys.stdin)["services"]["caddy"].get("volumes", [])
print(next((v["source"] for v in vols if v.get("target") == "/etc/caddy/ipfs-reference.caddy"), ""))
' 2>/dev/null || true)"
  for attempt in 1 2 3 4 5; do
    # Setup promotes files with an atomic rename. A file bind mount retains
    # the old inode, so reload can succeed while serving the previous domain
    # or TLS mode. Refresh only Caddy's mount when its bytes actually differ;
    # unchanged deployments keep the graceful reload path.
    if mounted="$("${COMPOSE[@]}" exec -T caddy cat "$host_site" 2>/dev/null)"; then
      stale=0
      if [ "$mounted" != "$(cat "$REPO_ROOT/deploy/Caddyfile.local")" ]; then stale=1; fi
      # The gateway snippet is a bind mount too. A container that predates it
      # has no such file at all, which is just as stale.
      if [ -n "$snippet_src" ] && [ "$("${COMPOSE[@]}" exec -T caddy cat /etc/caddy/ipfs-reference.caddy 2>/dev/null || true)" \
        != "$(cat "$snippet_src")" ]; then stale=1; fi
      if [ "${LOCAL_ATPROTO_PDS:-0}" = 1 ]; then
        wrapper="$("${COMPOSE[@]}" exec -T caddy cat /etc/caddy/Caddyfile)" || return 1
        if [ "$wrapper" != "$(cat "$REPO_ROOT/deploy/Caddyfile.atproto-pds")" ]; then stale=1; fi
      fi
      if [ "$stale" = 1 ]; then
        log "Caddyfile mount is stale; recreating Caddy before reload"
        "${COMPOSE[@]}" up -d --no-build --no-deps --force-recreate caddy || return 1
      fi
    else
      sleep 2
      continue
    fi
    if "${COMPOSE[@]}" exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1; then
      log "caddy reloaded (attempt $attempt)"
      return 0
    fi
    sleep 2
  done
  return 1
}
if [ "$TLS_MODE" = "external" ]; then
  # Nothing to reload: there is no caddy service in this project at all. The
  # operator's proxy is a separate piece of software with its own reload — and
  # `compose exec caddy` here would fail with "no such service", which reads as a
  # broken deploy rather than as the intended topology.
  log "VIDRA_TLS_MODE=external — no caddy service in this project, so there is nothing to reload here. If you changed routing or upstreams, reload YOUR proxy (nginx -s reload / systemctl reload nginx / the LB's console)."
elif ! reload_caddy; then
  "${COMPOSE[@]}" logs --tail=50 caddy >&2 || true
  die "caddy reload did not succeed after 5 attempts, so the edge is NOT serving deploy/Caddyfile.local — either it never started, or it is still serving the PREVIOUS configuration. The application containers are up and the database has already been migrated; nothing was rolled back. Caddy's last 50 log lines are above. Reproduce the adapt failure by hand:
  ./deploy/compose.sh exec caddy caddy validate --config /etc/caddy/Caddyfile
  ./deploy/compose.sh logs --tail=50 caddy
  ./deploy/compose.sh restart caddy
then re-run ./deploy/deploy.sh — it is idempotent."
fi

step "6/6 health probes"
probe() {
  local name="$1" url="$2" deadline
  deadline=$(( $(date +%s) + READY_TIMEOUT ))
  log "waiting up to ${READY_TIMEOUT}s for ${name} at ${url}"
  until curl -fsS -m 5 -o /dev/null "$url"; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      printf '[deploy] ERROR: %s never became healthy. Recent logs:\n' "$name" >&2
      "${COMPOSE[@]}" logs --tail=50 api frontend >&2 || true
      return 1
    fi
    sleep 3
  done
  log "${name} OK"
}

rc=0
probe "api /readyz"  "http://127.0.0.1:${HTTP_PORT}/readyz" || rc=1
# Deliberately `/` and not `/healthz`: a deploy gate runs ONCE and wants the
# strongest signal it can get — a full page render, with the api already proven
# ready one line above. The RECURRING container healthcheck in
# docker-compose.prod.yml is the cheap `/healthz` instead, so steady-state
# health never depends on render cost or on the api being up.
probe "frontend"     "http://127.0.0.1:${FRONTEND_PORT}/"   || rc=1

# EDGE PROBE. THE GAP THIS CLOSES: both probes above connect to 127.0.0.1 —
# INSIDE the box, to the loopback publishes, BYPASSING Caddy completely. They
# pass in full while the site serves nothing: a Caddyfile.local that adapts but
# reverse_proxies to the wrong upstream, a certificate that never issued, a
# caddy container that exited, a site address that does not match the hostname
# users type. Combined with a reload failure that was only ever a warning, a
# deploy could exit 0 with the public site dark. This is the one probe that
# answers the question the operator actually has.
#
# --resolve pins the connection to THIS host, so it tests the edge that was just
# deployed rather than whatever the public A record resolves to right now (it
# may still be propagating, or point at a proxy). /healthz is routed to the api
# by deploy/Caddyfile's @api matcher, so a 200 proves TLS termination, the site
# address, and one reverse_proxy hop all work.
#
# -k because the certificate is NOT what is under test and every VIDRA_TLS_MODE
# that runs an edge has to pass here: `internal` issues from Caddy's own CA and
# `acme-staging` from a deliberately untrusted root, neither of which curl has
# any reason to trust. A genuinely broken chain still fails loudly in a browser;
# this asks only "does the edge answer for this domain".
#
# The probe does not trigger extra ACME orders — Caddy manages issuance on its
# own schedule — so retrying it costs nothing against Let's Encrypt's limits.
#
# THE SCHEME AND THE DEADLINE ARE ARGUMENTS because the mode decides both:
# plain-http has no :443 to connect to, and `external` has nothing this deploy
# started, so there is nothing to WAIT for — it is one attempt or none.
EDGE_HOST="$(url_host "$(env_get PUBLIC_BASE_URL '')")"
probe_edge() {
  local scheme="$1" host="$2" timeout="$3" port deadline
  case "$scheme" in
    https) port=443 ;;
    *)     port=80  ;;
  esac
  deadline=$(( $(date +%s) + timeout ))
  log "waiting up to ${timeout}s for the edge at ${scheme}://${host}/healthz (pinned to 127.0.0.1:${port})"
  until curl -fsSk -m 5 -o /dev/null --resolve "${host}:${port}:127.0.0.1" "${scheme}://${host}/healthz"; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      return 1
    fi
    sleep 3
  done
  log "edge OK (${scheme}://${host})"
}
if [ -z "$EDGE_HOST" ]; then
  # Unreachable in the acme/internal modes, and in plain-http: all three run
  # require_real_domain, which dies on an empty PUBLIC_BASE_URL long before this
  # (as does the DNS preflight, in the two that run it). Reachable in external,
  # which runs neither — so this is a real branch, not only a guard against a
  # future edit. Note the ordering that makes plain-http safe here:
  # require_real_domain returns early when there is no Caddyfile.local, but
  # require_caddyfile_local has already refused that case.
  printf '[deploy] WARNING: PUBLIC_BASE_URL is empty, so the edge was NOT probed. The checks above only cover the loopback ports, behind whatever is terminating requests.\n' >&2
elif [ "$TLS_MODE" = "external" ]; then
  # ONE attempt, and a WARNING rather than a failure. The edge is the operator's:
  # it may be an nginx on this very host (in which case this probe is worth
  # having and usually passes), or a load balancer two networks away that
  # 127.0.0.1 can never reach. Failing the deploy on the second case would report
  # a successful deploy as broken. Nothing here was started by this run either,
  # so there is nothing to wait for — hence the zero deadline.
  if ! probe_edge https "$EDGE_HOST" 0; then
    printf '[deploy] WARNING: nothing answered https://%s/healthz on this host'"'"'s :443, so the edge was NOT verified. With VIDRA_TLS_MODE=external that is expected when your proxy/LB/CDN runs somewhere else — the deploy itself succeeded, and the api and frontend are healthy on 127.0.0.1:%s and :%s. If the proxy IS on this host, it is not routing yet: check its config against deploy/nginx-external.conf.example (upstreams, X-Forwarded-*, the /api /healthz /readyz /version /feeds /nodeinfo /.well-known split), then run '"'"'vidra doctor'"'"'.\n' \
      "$EDGE_HOST" "$HTTP_PORT" "$FRONTEND_PORT" >&2
  fi
elif [ "$TLS_MODE" = "plain-http" ]; then
  # Same probe, no TLS: Caddy is serving an `http://` site, so :443 is not
  # listening at all and https would fail for the right reason and the wrong one
  # at once.
  if ! probe_edge http "$EDGE_HOST" "$EDGE_TIMEOUT"; then
    printf '[deploy] ERROR: the plain-HTTP edge never answered for %s. The api and frontend are healthy on the loopback, so this is Caddy: a Caddyfile.local that adapts but routes wrong, or a container that is not running. Recent caddy logs:\n' "$EDGE_HOST" >&2
    "${COMPOSE[@]}" logs --tail=50 caddy >&2 || true
    printf '[deploy] Check by hand:\n  ./deploy/compose.sh ps caddy\n  ./deploy/compose.sh exec caddy caddy validate --config /etc/caddy/Caddyfile\n  ./deploy/compose.sh logs --tail=100 caddy\n' >&2
    rc=1
  fi
else
  if ! probe_edge https "$EDGE_HOST" "$EDGE_TIMEOUT"; then
    printf '[deploy] ERROR: the TLS edge never answered for %s. The api and frontend are healthy on the loopback, so this is Caddy: a Caddyfile.local that adapts but routes wrong, a certificate that never issued, or a container that is not running. Recent caddy logs:\n' "$EDGE_HOST" >&2
    "${COMPOSE[@]}" logs --tail=50 caddy >&2 || true
    printf '[deploy] Check by hand:\n  ./deploy/compose.sh ps caddy\n  ./deploy/compose.sh exec caddy caddy validate --config /etc/caddy/Caddyfile\n  ./deploy/compose.sh logs --tail=100 caddy\n' >&2
    rc=1
  fi
fi

if [ "$rc" -ne 0 ]; then
  cat >&2 <<EOF

[deploy] DEPLOY FAILED HEALTH CHECKS.
  Roll the application back with:   ./deploy/rollback.sh <previous-tag>
  If the failure is a schema change, restore the pre-deploy dump first:
      ./deploy/restore.sh ${DUMP:-backups/pre-deploy-<ts>.dump.gz}
EOF
  exit 1
fi

log "deploy complete"

# Only after a FIRST deploy, and only a pointer: on a fresh host nobody can sign
# in until the owner is claimed (every signup path answers 403), and an operator
# whose deploy just went green has no reason to know a second step exists. The
# signal is "there was no postgres container to dump", the one fact this run
# already holds that means a new database — so a routine deploy stays quiet, and
# so does an external-Postgres first deploy (no container to look at; the
# install and quickstart text still carries the step there). The token itself is
# never read or printed here: it is a one-time admin credential, deploy output
# lands in CI logs and tee'd files, and `vidra claim` prints it to a terminal only.
if [ "$FIRST_DEPLOY" -eq 1 ]; then
  log "Next: run \`vidra claim\` on this server to get the owner-claim link."
fi
