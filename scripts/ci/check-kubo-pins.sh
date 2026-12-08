#!/usr/bin/env bash
# Fail when the Kubo version pins tracked in this repo disagree.
#
# Kubo is pinned independently in three pieces of tooling: the opt-in IPFS
# manager runs the `ipfs/kubo:vX.Y.Z` image, the `ipfs-reference` Compose
# profile runs the same image pinned by digest, and the reference node installs a
# `kubo-vX.Y.Z` binary whose init helper asserts `ipfs version X.Y.Z`. Each has
# its own doc. Nothing tied them together, so bumping one left the others
# behind and every lane stayed green: the manager would run one Kubo while the
# reference node's runbook installed another, and init-node.py would refuse a
# binary its own README told the operator to fetch.
#
# Every pin is listed explicitly below, and each pattern must match at least
# once. A pin that vanishes (a file deleted, a path reworded, a tag switched to
# `latest`) is a FAILURE, never a quiet drop from the comparison: a check that
# compares fewer pins than it thinks it does is a check that passes by shrinking.
#
# Scope: only files tracked in THIS repo. The nested vidra-core / vidra-user /
# vidra-search checkouts are separate repos pinned at release tags; their pins
# are not read here. This script never changes a version (AGENTS.md rule 7).
#
# Usage: check-kubo-pins.sh [repo-root]   (default: this script's repo)
set -euo pipefail

log() { printf '[kubo-pins] %s\n' "$*"; }
die() { printf '[kubo-pins] ERROR: %s\n' "$*" >&2; exit 1; }

root=${1:-$(cd "$(dirname "$0")/../.." && pwd)}
[ -d "$root" ] || die "repo root $root is not a directory"

V='[0-9]+\.[0-9]+\.[0-9]+'
# <file relative to root>|<ERE matching one pin occurrence; the version is the
# only X.Y.Z inside the match>
pins=(
  "deploy/ipfs-manager.py|IMAGE = 'ipfs/kubo:v${V}'"
  "deploy/IPFS-MANAGER.md|ipfs/kubo:v${V}"
  "docker-compose.ipfs-reference.yml|image: ipfs/kubo:v${V}@sha256:[0-9a-f]{64}"
  "deploy/ipfs-reference/runtime/README.md|Kubo ${V}"
  "deploy/ipfs-reference/runtime/README.md|kubo-v${V}"
  "deploy/ipfs-reference/runtime/init-node.py|kubo-v${V}"
  "deploy/ipfs-reference/runtime/init-node.py|ipfs version ${V}"
  "deploy/ipfs-reference/runtime/init-node.py|Expected Kubo ${V}"
  "deploy/ipfs-reference/runtime/network-mode.py|kubo-v${V}"
  "deploy/ipfs-reference/runtime/vidra-reference-node.service|kubo-v${V}"
)

# The ipfs/kubo image is also pinned BY DIGEST in the Compose profile. A digest
# names bytes, not a version, so bumping the tag and leaving the digest would
# pass the version comparison while running the OLD image. Each digest is
# recorded here against the version it was resolved for (the multi-arch index,
# `docker buildx imagetools inspect ipfs/kubo:vX.Y.Z`); a bump must add a row.
digest_file="docker-compose.ipfs-reference.yml"
kubo_digests=(
  "0.43.0 sha256:63f5502f7a01b82a675e45bae81b2f5dfa90248ec4a86cd0a58c218347e1f2d2"
  "0.43.2 sha256:31b965f24ee47e3cb3832a5e3973f5102dd643932a9621a8c2fd7dbe5a0a799b"
)

found=""      # lines of "<version> <file>:<line>"
missing=""
for spec in "${pins[@]}"; do
  file=${spec%%|*}
  pattern=${spec#*|}
  if [ ! -r "$root/$file" ]; then
    missing="${missing}  ${file}: file is missing"$'\n'
    continue
  fi
  hits=$(grep -noE -- "$pattern" "$root/$file" || true)
  if [ -z "$hits" ]; then
    missing="${missing}  ${file}: no match for /${pattern}/"$'\n'
    continue
  fi
  while IFS= read -r hit; do
    line=${hit%%:*}
    version=$(printf '%s' "${hit#*:}" | grep -oE "$V")
    found="${found}${version} ${file}:${line}"$'\n'
  done <<< "$hits"
done

if [ -n "$missing" ]; then
  printf '[kubo-pins] ERROR: expected Kubo pin(s) not found (a vanished pin is not a pass):\n%s' "$missing" >&2
  exit 1
fi

versions=$(printf '%s' "$found" | cut -d' ' -f1 | sort -u)
if [ "$(printf '%s\n' "$versions" | wc -l | tr -d ' ')" -ne 1 ]; then
  {
    echo "[kubo-pins] ERROR: Kubo pins disagree ($(printf '%s' "$versions" | tr '\n' ' ')):"
    printf '%s' "$found" | sort -u | sed 's/^\([^ ]*\) \(.*\)$/  \2  \1/'
    echo "[kubo-pins] Bump every pin together, or none."
  } >&2
  exit 1
fi

image=$(grep -oE "image: ipfs/kubo:v${V}@sha256:[0-9a-f]{64}" "$root/$digest_file" | head -n1)
image_version=$(printf '%s' "$image" | grep -oE "$V")
image_digest=${image##*@}
want=""
for pair in "${kubo_digests[@]}"; do
  if [ "${pair%% *}" = "$image_version" ]; then want=${pair#* }; fi
done
[ -n "$want" ] || die "${digest_file} pins Kubo ${image_version} but no digest is recorded for that version in $(basename "$0")"
[ "$image_digest" = "$want" ] || die "${digest_file} pins ipfs/kubo:v${image_version} at ${image_digest}, but the digest recorded for ${image_version} is ${want}: the tag and the digest name different images"

files=$(printf '%s' "$found" | cut -d' ' -f2 | cut -d: -f1 | sort -u | wc -l | tr -d ' ')
count=$(printf '%s' "$found" | wc -l | tr -d ' ')
log "OK: ${count} Kubo pins in ${files} files agree on ${versions}."
