#!/bin/sh
# Reference Kubo node configuration for the `ipfs-reference` Compose profile.
#
# docker-compose.ipfs-reference.yml bind-mounts this file into /container-init.d.
# The Kubo image's entrypoint (start_ipfs) runs it on EVERY container start,
# after `ipfs init` and before `ipfs daemon`, as the unprivileged ipfs user. It
# re-asserts every setting each time, so a hand edit to the repo config
# (or a Kubo upgrade that changes a default) is undone at the next start
# instead of drifting silently. Any refusal below exits non-zero, the entrypoint
# stops, and the node does not start: a node that came up with a missing
# token or a wildcard listener would be worse than no node.
#
# Rules this encodes (spec 2026-09-20 section 0.4, rulings of 2026-12-05):
#   * The gateway serves verifiable responses only (raw blocks and CAR):
#     Gateway.DeserializedResponses=false. Caddy refuses the rest as well
#     (deploy/Caddyfile.ipfs-gateway.on); this is the node's own half.
#   * It serves only what this node holds: Gateway.NoFetch=true, no swarm,
#     no bootstrap peers, no routing. No DNSLink, no /routing/v1.
#   * The gateway listens ONLY on the address the node has on ipfs-ref-gw (the
#     network only Caddy joins), and the RPC ONLY on its address on ipfs-ref-rpc
#     (the network only the enroller will join). Never 0.0.0.0: the image's
#     default would put the add-capable RPC on every network the node is on.
#   * NETWORK MEMBERSHIP IS THE CONTROL on the RPC listener, not the token.
#     Kubo's API.Authorizations check covers /api/v0 only: the same listener
#     also carries debug, metrics and log endpoints that take no token at all.
#     The token narrows what the enroller (the only other member of
#     ipfs-ref-rpc) can call to the paths its client uses (vidra-core
#     internal/ipfsreference/kubo); Kubo always allows /api/v0/version.
#   * The token never appears on a command line (it would be readable in the
#     process list): the setting is written with a placeholder and the bytes
#     are substituted into the config file from the secret file.
#   * Blocks are stored as URL references to the origin (urlstore), never as
#     local file references (filestore).
#
# POSIX sh on purpose: the Kubo image's shell is busybox.
set -eu

die() { printf '[ipfs-reference-node] ERROR: %s\n' "$*" >&2; exit 1; }
log() { printf '[ipfs-reference-node] %s\n' "$*"; }

command -v ipfs >/dev/null 2>&1 || die "ipfs is not on PATH"

token_file=${IPFS_REFERENCE_RPC_TOKEN_PATH:-/run/secrets/ipfs_reference_rpc_token}
rpc_ip=${IPFS_REFERENCE_KUBO_RPC_IP:-}
gw_ip=${IPFS_REFERENCE_KUBO_GW_IP:-}
max_concurrent=${IPFS_REFERENCE_GATEWAY_MAX_CONCURRENT:-256}

is_ipv4() { printf '%s' "$1" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}'; }
# An unspecified address would bind every interface, which is exactly the
# exposure the per-network addresses exist to prevent.
is_ipv4 "$rpc_ip" || die "IPFS_REFERENCE_KUBO_RPC_IP must be this node's IPv4 address on ipfs-ref-rpc (got '${rpc_ip}')"
is_ipv4 "$gw_ip" || die "IPFS_REFERENCE_KUBO_GW_IP must be this node's IPv4 address on ipfs-ref-gw (got '${gw_ip}')"
[ "$rpc_ip" != 0.0.0.0 ] && [ "$gw_ip" != 0.0.0.0 ] || die "refusing to listen on 0.0.0.0"
[ "$rpc_ip" != "$gw_ip" ] || die "the RPC and gateway addresses must be on different networks"
printf '%s' "$max_concurrent" | grep -Eqx '[1-9][0-9]{0,5}' || die "IPFS_REFERENCE_GATEWAY_MAX_CONCURRENT must be a positive integer"

[ -f "$token_file" ] && [ -r "$token_file" ] || die "RPC token file ${token_file} is missing or unreadable by uid $(id -u)"
config_file="${IPFS_PATH:?IPFS_PATH is not set}/config"
[ -f "$config_file" ] || die "no Kubo config at ${config_file}"
# Same shape as deploy/ipfs-reference/runtime/init-node.py, checked on the FILE
# so the token is never held in a variable or passed as an argument. The
# charset also keeps it safe inside a JSON string and an awk replacement
# (no quote, backslash or &).
awk 'END { exit !(NR == 1) }' "$token_file" || die "RPC token file must hold exactly one line"
grep -Eqx '[A-Za-z0-9_-]{40,128}' "$token_file" || die "RPC token must be 40-128 characters of [A-Za-z0-9_-]"

set_json() { ipfs config --json "$1" "$2" >/dev/null; }
set_str() { ipfs config "$1" "$2" >/dev/null; }

# Listeners.
set_str Addresses.API "/ip4/${rpc_ip}/tcp/5001"
set_str Addresses.Gateway "/ip4/${gw_ip}/tcp/8080"
set_json Addresses.Swarm '[]'
set_json Addresses.Announce '[]'
set_json Addresses.AppendAnnounce '[]'

# No network: nothing to dial, nothing to announce, no remote configuration.
# AutoConf off with "auto" placeholders left in place fails daemon start, so
# every field AutoConf resolves is emptied too.
set_json Bootstrap '[]'
set_json AutoConf.Enabled false
set_json AutoTLS.Enabled false
set_json DNS.Resolvers '{}'
set_json Routing.DelegatedRouters '[]'
set_json Ipns.DelegatedPublishers '[]'
set_str Routing.Type none
set_json Discovery.MDNS.Enabled false
set_json Provide.Enabled false

# No peers, no relays, no HTTP block retrieval from providers (all exist in
# 0.43.0's config structs: Peering.Peers, Swarm.RelayClient/RelayService,
# HTTPRetrieval.Enabled).
set_json Peering.Peers '[]'
set_json Swarm.RelayClient.Enabled false
set_json Swarm.RelayService.Enabled false
set_json HTTPRetrieval.Enabled false

# Gateway: verifiable responses, local content only.
set_json Gateway.NoFetch true
set_json Gateway.DeserializedResponses false
set_json Gateway.NoDNSLink true
set_json Gateway.ExposeRoutingAPI false
set_json Gateway.MaxConcurrentRequests "$max_concurrent"

# DAG shape, pinned rather than left to version defaults: these decide the
# root CID of a tree, and a long video puts thousands of segments in one
# directory, which is exactly where the HAMT sharding threshold bites. The
# values ARE Kubo's defaults (config/import.go, identical in 0.43.0 and
# 0.43.2), because vidra-core's golden root (internal/ipfsreference, core#701)
# was proven with defaults. Setting them makes a future default change a
# no-op here instead of a silent re-root of the catalogue. CID version, raw
# leaves and the 1 MiB chunker are sent on every add by the enroller's client
# (params.go AddQuery), so they are not repeated here.
# Not set: Import.UnixFSPBNodeFieldOrder. It first exists in 0.43.2 (default
# links-first, the only order 0.43.0 writes); add it, as links-first, in the
# same change that bumps the Kubo pin.
set_str Import.HashFunction sha2-256
set_json Import.UnixFSFileMaxLinks 174
set_str Import.UnixFSDAGLayout balanced
set_json Import.UnixFSDirectoryMaxLinks 0
set_json Import.UnixFSHAMTDirectoryMaxFanout 256
set_str Import.UnixFSHAMTDirectorySizeThreshold 256KiB
set_str Import.UnixFSHAMTDirectorySizeEstimation links

# URL references to the origin, never local file references.
set_json Experimental.UrlstoreEnabled true
set_json Experimental.FilestoreEnabled false

# The token reaches the enroller's calls only. AllowedPaths are PREFIXES, so
# each pin command is listed rather than /api/v0/pin (which would also allow
# pin/remote, pin/update and pin/verify).
# block/get is how the withdrawal sweep lists a dag-pb node's links: it reads
# that one block from this node's own store and opens nothing else. `refs` is
# deliberately NOT allowed: Kubo's refs fetches every child it prints, so on
# this node it reads each media chunk back through the origin, and once a
# video is withdrawn the origin refuses those reads and the listing fails for
# good (found live against 0.43.2; vidra-core before the release that uses
# block/get could never finish a withdrawal for that reason).
placeholder=VIDRA_REFERENCE_RPC_TOKEN_PLACEHOLDER
set_json API.Authorizations "{\"vidra-reference-enroller\":{\"AuthSecret\":\"bearer:${placeholder}\",\"AllowedPaths\":[\"/api/v0/add\",\"/api/v0/pin/add\",\"/api/v0/pin/ls\",\"/api/v0/pin/rm\",\"/api/v0/block/get\",\"/api/v0/block/rm\",\"/api/v0/filestore/ls\"]}}"
# Substitute the token from the secret file. awk reads the token file first
# (NR == FNR), so the bytes travel file -> awk -> file and never through argv.
# Exactly one substitution, or the placeholder (an AuthSecret anyone could
# guess) would be left standing.
umask 077
tmp_config="${config_file}.vidra-token.$$"
awk -v ph="$placeholder" '
  NR == FNR { token = $0; next }
  { n += gsub(ph, token); print }
  END { exit (n == 1 ? 0 : 3) }
' "$token_file" "$config_file" > "$tmp_config" || { rm -f "$tmp_config"; die "could not place the RPC token in ${config_file}"; }
chmod 0600 "$tmp_config"
mv -f "$tmp_config" "$config_file"

log "configured: rpc ${rpc_ip}:5001, gateway ${gw_ip}:8080, raw/CAR only, no fetch, no swarm"
