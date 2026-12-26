#!/usr/bin/env bash
# perf/bench.sh <label> — closed-loop HTTP baseline against a LOCAL, disposable
# vidra-core api seeded with perf/seed.sql. Never point this at a real instance:
# it registers an account and generates sustained load.
#
# Why two families of rows: anonymous feed/search/detail routes sit behind core's
# 15 s single-flight cache, so the same URL measures a cache HIT; signed-in
# routes have no application cache, so every request pays the full query path
# (Postgres buffers warm). Cold-buffer numbers need a Postgres restart plus
# dropped page cache and are recorded separately in PERFORMANCE.md.
set -euo pipefail

log() { printf '%s\n' "$*" >&2; }
die() { log "bench: $*"; exit 1; }

label=${1:?usage: bench.sh <label>}
API=${API:-http://127.0.0.1:18080/api/v1}
DATABASE_URL=${DATABASE_URL:?set DATABASE_URL to the disposable bench database}
C=${C:-8}; D=${D:-8s}
here=$(cd "$(dirname "$0")" && pwd)
load=${LOADGEN:-$here/loadgen/loadgen}
[ -x "$load" ] || (cd "$here/loadgen" && go build -o loadgen .) || die "cannot build loadgen"
case "$API" in http://127.0.0.1:*|http://localhost:*) ;; *) die "refusing non-loopback API $API" ;; esac

pw='Bench-Passw0rd-xyz!'
curl -fsS -o /dev/null -X POST "$API/auth/register" -H 'content-type: application/json' \
  -d "{\"username\":\"benchviewer\",\"email\":\"benchviewer@example.test\",\"password\":\"$pw\"}" 2>/dev/null \
  && psql "$DATABASE_URL" -q -v ON_ERROR_STOP=1 -f "$here/seed-viewer.sql"
tok=$(curl -fsS -X POST "$API/auth/login" -H 'content-type: application/json' \
  -d "{\"identifier\":\"benchviewer\",\"password\":\"$pw\"}" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')
[ -n "$tok" ] || die "login failed"
hot=$(psql "$DATABASE_URL" -Atc "SELECT video_id FROM comments GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1")
vid=$(psql "$DATABASE_URL" -Atc "SELECT id FROM videos WHERE privacy='public' AND state='published' ORDER BY created_at DESC OFFSET 500 LIMIT 1")

auth="Authorization: Bearer $tok"
search=()
for t in sourdough telescope calculus motorcycle watercolor typography nebula boulder marathon endgame; do
  search+=("$API/videos/search?q=$t&limit=24")
done
run() { "$load" -c "$C" -d "$D" "$@"; }

psql "$DATABASE_URL" -Atc "SELECT pg_stat_statements_reset()" >/dev/null 2>&1 || log "pg_stat_statements unavailable; no per-query table"
echo "## $label  (c=$C d=$D)"
run -l anon_feed_recent_hit    "$API/videos?limit=24"
run -l anon_feed_trending_hit  "$API/videos?limit=24&sort=trending"
run -l anon_search_rotating    "${search[@]}"
run -l anon_video_detail       "$API/videos/$vid"
run -l anon_comments_hot50k    "$API/videos/$hot/comments?limit=20"
run -l anon_channel_videos     "$API/channels/chan1/videos?limit=24"
run -l anon_recommendations    "$API/videos/$vid/recommendations"
run -l auth_feed_recent    -H "$auth" "$API/videos?limit=24"
run -l auth_feed_trending  -H "$auth" "$API/videos?limit=24&sort=trending"
run -l auth_search         -H "$auth" "${search[@]}"
run -l auth_subs_videos    -H "$auth" "$API/me/subscriptions/videos?limit=24"
run -l auth_subscriptions  -H "$auth" "$API/me/subscriptions?limit=15"
run -l auth_video_detail   -H "$auth" "$API/videos/$vid"
run -l auth_history        -H "$auth" "$API/me/history?limit=24"
echo
echo "### statements by total time"
psql "$DATABASE_URL" -Atc "SELECT calls, round(mean_exec_time::numeric,1) AS mean_ms, round(total_exec_time::numeric/1000,1) AS total_s, substring(query from '-- name: (\w+)') FROM pg_stat_statements WHERE calls > 5 AND query LIKE '-- name:%' ORDER BY total_exec_time DESC LIMIT 15" 2>/dev/null || true
